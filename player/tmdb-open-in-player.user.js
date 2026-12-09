// ==UserScript==
// @name         TMDb - Open in RSS Player
// @namespace    https://github.com/ibaciu6/rss-generator
// @version      1.3.0
// @description  On TMDb pages: adds an "Open in RSS Player" button. Inside the RSS Player frame: reports the current TMDb URL/title so "Get the TMDb id" can read the page you are on.
// @match        https://www.themoviedb.org/*
// @match        https://themoviedb.org/*
// @run-at       document-start
// @grant        none
// @downloadURL  https://raw.githubusercontent.com/ibaciu6/rss-generator/main/player/tmdb-open-in-player.user.js
// @updateURL    https://raw.githubusercontent.com/ibaciu6/rss-generator/main/player/tmdb-open-in-player.user.js
// ==/UserScript==

(() => {
    'use strict';

    const PLAYER_BASE = 'https://ibaciu6.github.io/rss-generator/player/';
    const BUTTON_ID = 'rss-player-open-btn';

    // /movie/550-fight-club, /tv/1399-game-of-thrones, /tv/1399/season/1/episode/1
    const TMDB_PAGE_RE = /^\/(movie|tv)\/(\d+)(?:-[^/]*)?(?:\/season\/(\d+)(?:\/episode\/(\d+))?)?(?:\/|$)/i;

    function parsePath(pathname) {
        const m = TMDB_PAGE_RE.exec(pathname || '');
        if (!m) return null;
        const type = m[1].toLowerCase() === 'tv' ? 'tv' : 'movie';
        const tmdb = m[2];
        const season = m[3] ? String(parseInt(m[3], 10)) : '';
        const episode = m[4] ? String(parseInt(m[4], 10)) : '';
        if (!tmdb) return null;
        if ((season && !episode) || (!season && episode)) {
            // Season-only pages are valid on TMDb but the player expects episode pairs.
            // Keep season/episode only when both exist.
            return { type, tmdb, season: '', episode: '' };
        }
        return { type, tmdb, season, episode };
    }

    function playerUrl(params) {
        const url = new URL(PLAYER_BASE);
        url.searchParams.set('tmdb', params.tmdb);
        url.searchParams.set('type', params.type);
        if (params.type === 'tv' && params.season && params.episode) {
            url.searchParams.set('season', params.season);
            url.searchParams.set('episode', params.episode);
        }
        return url.toString();
    }

    // ---------------------------------------------------------------------
    // Frame-reporter mode: when TMDb is embedded inside the RSS Player,
    // answer the player's locate/follow messages with the current page URL
    // and title. This is the logic from the old "TMDb frame reporter"
    // userscript, kept so "Get the TMDb id" works when the frame is used.
    // ---------------------------------------------------------------------
    function runFrameReporter() {
        const LOCATE = 'rss-player:locate';
        const FOLLOW = 'rss-player:follow';
        const LOCATION = 'rss-player:location';
        const PLAYER_ORIGIN_RE =
            /^(?:https:\/\/ibaciu6\.github\.io|null|http:\/\/(?:localhost|127\.0\.0\.1)(?::\d+)?)$/;

        // Where answers go, learned from the player's own question and only
        // from an allowed origin. Before that there is nobody to tell.
        let playerOrigin = null;
        let lastSent = '';
        let queued = false;

        function send(extra) {
            const page = {
                type: LOCATION,
                href: window.location.href,
                title: document.title || ''
            };
            for (const key in extra) page[key] = extra[key];
            // "null" is not a valid targetOrigin, so a file:// player is
            // answered with "*"; every other player gets its own origin.
            window.parent.postMessage(page, playerOrigin === 'null' ? '*' : playerOrigin);
            lastSent = page.href + '\n' + page.title;
        }

        function announce() {
            queued = false;
            if (!playerOrigin) return;
            if (window.location.href + '\n' + (document.title || '') === lastSent) return;
            send({});
        }

        function queueAnnounce() {
            if (queued) return;
            queued = true;
            setTimeout(announce, 60);
        }

        // TMDb navigates with Turbo and history.pushState, neither of which
        // fires `load`, so patch history methods and listen for turbo events.
        ['pushState', 'replaceState'].forEach((method) => {
            const original = history[method];
            history[method] = function () {
                const result = original.apply(this, arguments);
                queueAnnounce();
                return result;
            };
        });

        window.addEventListener('popstate', queueAnnounce);
        window.addEventListener('hashchange', queueAnnounce);
        document.addEventListener('turbo:load', queueAnnounce);
        document.addEventListener('DOMContentLoaded', queueAnnounce);

        // Title arrives in its own write after the address.
        function watchTitle() {
            const title = document.querySelector('title');
            if (!title || typeof MutationObserver === 'undefined') return;
            new MutationObserver(queueAnnounce).observe(title, {
                childList: true,
                characterData: true,
                subtree: true
            });
        }

        watchTitle();
        document.addEventListener('DOMContentLoaded', watchTitle);

        window.addEventListener('message', (event) => {
            if (event.source !== window.parent) return;
            if (!PLAYER_ORIGIN_RE.test(event.origin)) return;
            const data = event.data;
            if (!data || typeof data.type !== 'string') return;
            if (data.type === LOCATE) {
                playerOrigin = event.origin;
                send({ id: data.id });
            } else if (data.type === FOLLOW) {
                playerOrigin = event.origin;
                send({});
            }
        });
    }

    // ---------------------------------------------------------------------
    // Top-level mode: add an "Open in RSS Player" button on TMDb pages.
    // ---------------------------------------------------------------------
    function runOpenInPlayerButton() {
        function ensureStyle() {
            if (document.getElementById('rss-player-open-style')) return;
            const style = document.createElement('style');
            style.id = 'rss-player-open-style';
            style.textContent = `
                #${BUTTON_ID} {
                    position: fixed;
                    right: 16px;
                    bottom: 16px;
                    z-index: 2147483647;
                    background: #01b4e4;
                    color: #032541;
                    border: none;
                    border-radius: 999px;
                    padding: 10px 14px;
                    font: 700 13px/1.2 system-ui, -apple-system, sans-serif;
                    cursor: pointer;
                    box-shadow: 0 4px 14px rgba(0,0,0,.25);
                }
                #${BUTTON_ID}:hover { filter: brightness(1.05); }
                #${BUTTON_ID}[hidden] { display: none !important; }
            `;
            (document.documentElement || document.body || document.head).appendChild(style);
        }

        function ensureButton() {
            let btn = document.getElementById(BUTTON_ID);
            if (btn) return btn;
            ensureStyle();
            btn = document.createElement('button');
            btn.id = BUTTON_ID;
            btn.type = 'button';
            btn.textContent = 'Open in RSS Player';
            btn.title = 'Open this TMDb title in RSS Player';
            btn.addEventListener('click', () => {
                const params = parsePath(location.pathname);
                if (!params) return;
                window.open(playerUrl(params), '_blank', 'noopener,noreferrer');
            });
            (document.documentElement || document.body).appendChild(btn);
            return btn;
        }

        function sync() {
            const params = parsePath(location.pathname);
            const btn = ensureButton();
            if (!params) {
                btn.hidden = true;
                return;
            }
            btn.hidden = false;
            const label = params.type === 'tv' ? 'TV' : 'Movie';
            btn.textContent = `Open ${label} in RSS Player`;
            btn.title = playerUrl(params);
        }

        // TMDb uses SPA-style navigation; update on URL changes.
        const _pushState = history.pushState;
        history.pushState = function (...args) {
            const ret = _pushState.apply(this, args);
            setTimeout(sync, 0);
            return ret;
        };
        const _replaceState = history.replaceState;
        history.replaceState = function (...args) {
            const ret = _replaceState.apply(this, args);
            setTimeout(sync, 0);
            return ret;
        };
        window.addEventListener('popstate', () => setTimeout(sync, 0));
        document.addEventListener('turbo:load', () => setTimeout(sync, 0));
        window.addEventListener('pageshow', () => setTimeout(sync, 0));

        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', sync, { once: true });
        } else {
            sync();
        }
        // Fallback for cases where navigation events are missed.
        setInterval(sync, 1500);
    }

    if (window.top !== window) {
        runFrameReporter();
    } else {
        runOpenInPlayerButton();
    }
})();
