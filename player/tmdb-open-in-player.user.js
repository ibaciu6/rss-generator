// ==UserScript==
// @name         TMDb - Open in RSS Player
// @namespace    rss-generator
// @version      1.0
// @description  Adds an "Open in RSS Player" button on TMDb movie/TV pages.
// @match        https://www.themoviedb.org/*
// @match        https://themoviedb.org/*
// @run-at       document-idle
// @grant        none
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
        document.documentElement.appendChild(style);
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
        document.documentElement.appendChild(btn);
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

    sync();
    // Fallback for cases where navigation events are missed.
    setInterval(sync, 1500);
})();
