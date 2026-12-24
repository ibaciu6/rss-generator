"""Batch B of the 2026-12-19 feed-items audit (#4 boilerplate).

Syndication footers and head junk: WP appeared-first (EN/RO), Medium,
Schneier Posted/Comments, SecurityAffairs follow-me, APADOR Etichete,
buletin CITEȘTE ȘI, b365 related list, computerblog Galerie foto,
TorrentFreak From: TF, hackingpassion/malwarebytes/recorder promos,
pressone/digital-citizen/ministerul/buletin head junk. Whole-block
anchored and position-guarded so prose quoting the same words survives;
idempotent because fix_feeds re-applies removals every run.
"""
from __future__ import annotations

from bs4 import BeautifulSoup

from scripts.enrichers.removal_modules import apply_modules

PROSE = (
    "<p>The first real paragraph of the article, long enough to be "
    "unmistakably prose and to anchor the head and tail positions.</p>"
    "<p>A second paragraph with the substance of the piece in it.</p>"
    "<p>A third paragraph, so the footer that follows is at the tail.</p>"
)


def _text(html: str) -> str:
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


def _apply(html: str, *modules: str) -> str:
    out = apply_modules(html, list(modules))
    assert apply_modules(out, list(modules)) == out  # idempotent
    return out


# ---- generic boilerplate footers ------------------------------------------


def test_wp_appeared_first_footer_with_thank_you():
    html = PROSE + (
        "<p>Thank you for being a Ghacks reader. The post "
        '<a href="https://www.ghacks.net/x/">Some Title</a> appeared '
        'first on <a href="https://www.ghacks.net">gHacks</a>.</p>'
    )
    out = _text(_apply(html, "boilerplate"))
    assert "appeared first" not in out
    assert "Thank you for being" not in out
    assert "third paragraph" in out


def test_wp_appeared_first_missing_site_name_and_romanian_variant():
    manafu = PROSE + "<p>The post Un titlu oarecare appeared first on .</p>"
    assert "appeared first" not in _text(_apply(manafu, "boilerplate"))
    nwradu = PROSE + (
        "<p>Articolul <a href='https://www.nwradu.ro/x/'>Un titlu</a> "
        "a apărut pe <a href='https://www.nwradu.ro'>nwradu blog</a>.</p>"
    )
    assert "a apărut pe" not in _text(_apply(nwradu, "boilerplate"))


def test_wp_footer_sharing_a_paragraph_keeps_the_real_sentence():
    html = PROSE + (
        "<p>That is the whole story. The post Some Title appeared "
        "first on gHacks.</p>"
    )
    out = _text(_apply(html, "boilerplate"))
    assert "That is the whole story." in out
    assert "appeared first" not in out


def test_medium_footer_and_its_hr():
    html = PROSE + (
        "<hr/><p><a href='https://doublepulsar.com/x'>Some Title</a> was "
        "originally published in <a href='https://doublepulsar.com'>"
        "DoublePulsar</a> on Medium, where people are continuing the "
        "conversation by highlighting and responding to this story.</p>"
    )
    out = _apply(html, "boilerplate")
    assert "originally published" not in _text(out)
    assert "<hr" not in out


def test_posted_comments_tail():
    html = PROSE + (
        "<p><a href='https://www.schneier.com/x' rel='bookmark'>Posted on "
        "December 10, 2026 at 7:03 AM</a> • "
        "<a href='https://www.schneier.com/x#comments'>8 Comments</a></p>"
    )
    assert "Posted on" not in _text(_apply(html, "boilerplate"))


def test_follow_me_signature_block():
    html = PROSE + (
        "<p><strong>Follow me on Twitter:</strong> "
        "<a href='https://twitter.com/securityaffairs'>@securityaffairs</a> "
        "<strong>and</strong> <a href='https://facebook.com/x'>Facebook</a> "
        "<strong>and</strong> <a href='https://infosec.exchange/x'>"
        "Mastodon</a></p>"
        "<p><a href='https://linkedin.com/x'><strong>Pierluigi Paganini"
        "</strong></a></p>"
        "<p><strong>(</strong><a href='https://securityaffairs.co'>"
        "<strong>SecurityAffairs</strong></a> <strong>– hacking, Poland)"
        "</strong></p>"
    )
    out = _text(_apply(html, "boilerplate"))
    assert "Follow me" not in out
    assert "Pierluigi" not in out
    assert "third paragraph" in out


def test_etichete_tag_list_in_footer():
    html = PROSE + (
        "<footer><span><strong>Etichete:</strong><span> "
        "<a href='https://apador.org/tag/x/' rel='tag'>ajutoare Ucraina</a>, "
        "<a href='https://apador.org/tag/y/' rel='tag'>transparență</a>"
        "</span></span></footer>"
    )
    assert "Etichete" not in _text(_apply(html, "boilerplate"))


def test_citeste_si_related_link_anywhere_but_prose_kept():
    related = (
        PROSE
        + "<p><strong>CITEȘTE ȘI: <a href='https://buletin.de/x/'>"
          "Altă știre despre București și tramvaie</a></strong></p>"
        + PROSE
    )
    assert "CITEȘTE" not in _text(_apply(related, "boilerplate"))
    prose = (
        PROSE
        + "<p>Citește și motivarea instanței în procesul intentat de "
          "asociație, pentru că acolo sunt toate argumentele juridice "
          "care contează în acest caz complicat.</p>"
        + PROSE
    )
    assert _apply(prose, "boilerplate") == prose


def test_related_heading_plus_link_list():
    html = PROSE + (
        "<h3><em>Te-ar mai putea interesa și:</em></h3><ul>"
        "<li><em><a href='https://b365.ro/a/'>Prima știre</a></em></li>"
        "<li><em><a href='https://b365.ro/b/'>A doua știre</a></em></li></ul>"
    )
    out = _text(_apply(html, "boilerplate"))
    assert "Te-ar mai putea" not in out
    assert "Prima știre" not in out
    # Same heading over prose is a section, not chrome.
    section = PROSE + "<h3>Citește și</h3>" + PROSE
    assert "Citește și" in _text(_apply(section, "boilerplate"))


def test_from_tf_and_gallery_label():
    tf = PROSE + (
        "<p>From: <a href='https://torrentfreak.com/'>TF</a>, for the "
        "latest news on copyright battles, piracy and more.</p>"
    )
    assert "From:" not in _text(_apply(tf, "boilerplate"))
    gallery = PROSE + (
        "<h2>Galerie foto</h2><figure><img src='https://x.ro/a.jpg'/>"
        "</figure>"
    )
    out = _apply(gallery, "boilerplate")
    assert "Galerie foto" not in _text(out)
    assert "a.jpg" in out  # the photos are content; only the label goes


def test_footer_phrases_in_mid_article_prose_survive():
    html = (
        PROSE
        + "<p>The post appeared first on the author's own blog, she "
          "explained, and only later in the newspaper.</p>"
        + PROSE + PROSE
    )
    assert _apply(html, "boilerplate") == html


# ---- head junk -------------------------------------------------------------


def test_head_date_and_caption_lines():
    ministerul = (
        "<div><span>Data publicării</span> <time>12 noiembrie 2026</time>"
        "</div>" + PROSE
    )
    out = _text(_apply(ministerul, "boilerplate"))
    assert "Data publicării" not in out
    assert out.startswith("The first real paragraph")
    buletin = (
        "<figure><img src='https://buletin.de/a.jpg'/>"
        "<figcaption>Foto: Inquam Photos/Octav Ganea</figcaption></figure>"
        + PROSE
    )
    out = _apply(buletin, "boilerplate")
    assert "Inquam" not in _text(out)
    assert "a.jpg" in out


def test_duplicated_head_caption():
    html = (
        "<p>European University Institute, Florența</p>"
        "<p>European University Institute, Florența</p>" + PROSE
    )
    assert _text(_apply(html, "boilerplate")).count(
        "European University Institute"
    ) == 1


def test_article_head_cluster_pressone_and_schneier():
    pressone = (
        "<div><p>European University Institute, Florența</p></div>"
        "<div><p>European University Institute, Florența</p></div>"
        "<h1>Cum e reimaginată Europa unită în inima Florenței</h1>"
        "<div><a href='https://pressone.ro/autor/x'><p>Adrian Mihălțianu"
        "</p></a></div><p>Viața</p><p>15/ 12/ 2026</p>" + PROSE
    )
    out = _text(_apply(pressone, "article-head", "boilerplate"))
    assert out.startswith("The first real paragraph")
    schneier = (
        "<div><h2>Character.ai Wants to Sell Its Personal Data</h2>"
        "<p>This is a current list of where I am scheduled to speak.</p>"
        + PROSE + "</div>"
    )
    out = _text(_apply(schneier, "article-head"))
    assert "Character.ai Wants" not in out
    # A short intro sentence after the heading is the article.
    assert "current list" in out


def test_article_head_needs_a_heading_and_prose_after():
    assert _apply(PROSE, "article-head") == PROSE
    heading_only = "<h1>A Title With Several Words In It</h1><p>Short.</p>"
    assert _apply(heading_only, "article-head") == heading_only


def test_byline_head_digital_citizen():
    html = (
        "<ul><li><a href='https://www.digitalcitizen.ro/author/x/'>"
        "Ciprian Adrian Rusen</a></li><li>30.07.2026</li></ul>"
        "<div><div>recenzie</div><img src='https://x.ro/a.jpg'/>"
        "<div><div>Rating</div></div></div>" + PROSE
    )
    out = _apply(html, "byline-head")
    text = _text(out)
    assert text.startswith("The first real paragraph")
    assert "Rating" not in text
    assert "a.jpg" in out
    # A short standfirst is not a byline cluster.
    standfirst = "<p>Pe scurt.</p>" + PROSE
    assert _apply(standfirst, "byline-head") == standfirst


# ---- per-feed promos --------------------------------------------------------


def test_course_promo_keeps_sources():
    html = PROSE + PROSE + (
        "<p>My Ethical Hacking Complete Course Zero to Expert takes you "
        "there step by step, hands-on, from your first day.</p>"
        "<p><strong>→ <a href='https://udemy.com/x'>Join my complete "
        "ethical hacking course</a></strong></p>"
        "<p><strong>Hacking is not a hobby but a way of life.</strong></p>"
        "<p><em>Sources:</em></p>"
        "<p><em><a href='https://lists.openwall.net/x'>Linux kernel "
        "patch</a></em></p>"
    )
    out = _text(_apply(html, "course-promo"))
    assert "Ethical Hacking Complete Course" not in out
    assert "Sources:" in out
    assert "Linux kernel patch" in out


def test_product_promo_card_goes_whole():
    html = PROSE + (
        "<hr/><div><div><figure><img src='https://x.ro/promo.jpg'/>"
        "</figure></div><div><h3>Someone’s got their eye on your "
        "personal information. Make sure it’s us.</h3></div>"
        "<div><p><a href='https://malwarebytes.com/x'>PROTECT YOUR "
        "IDENTITY</a></p></div></div>"
    )
    out = _apply(html, "product-promo")
    assert "PROTECT YOUR IDENTITY" not in _text(out)
    assert "promo.jpg" not in out
    assert "third paragraph" in _text(out)
    # A product mention in prose, no CTA, stays.
    mention = PROSE + (
        "<p>Malwarebytes Scam Guard is one of several tools readers "
        "asked about, and the company says it analyses screenshots.</p>"
    )
    assert _apply(mention, "product-promo") == mention


def test_podcast_promo_and_newsletter_tail():
    recorder = PROSE + (
        "<p>Invitată: Elena Calistru, fondatoare Funky Citizens.</p><hr/>"
        "<p><em><a href='https://youtube.com/x'>„Politică la minut” </a>"
        "e un podcast în care Răzvan Petri și Vlad Adamescu îți aduc "
        "explicații clare despre funcționarea sistemelor politice.</em></p>"
    )
    out = _apply(recorder, "podcast-promo")
    assert "podcast în care" not in _text(out)
    assert "Invitată" in _text(out)
    buletin = PROSE + PROSE + (
        "<div><div><p>Newsletter BdB</p><h2>Bucureștiul, explicat pe "
        "înțelesul tău.</h2><p>Cele mai importante știri, trimise direct "
        "la tine în inbox.</p></div><div><iframe "
        "src='https://buletindebucuresti.substack.com/embed'></iframe>"
        "</div></div>"
    )
    out = _apply(buletin, "newsletter-tail")
    assert "Newsletter BdB" not in _text(out)
    assert "substack" not in out
    assert "third paragraph" in _text(out)


def test_clean_body_is_byte_identical():
    assert apply_modules(PROSE, ["boilerplate", "article-head",
                                 "byline-head", "course-promo",
                                 "product-promo", "podcast-promo",
                                 "newsletter-tail"]) == PROSE


def test_revoblog_citeste_si_aside_card():
    # revoblog: labelled aside, heading div with "...", thumbnail link card.
    html = PROSE + (
        '<aside aria-label="Citește și"><div>Citește și...</div>'
        '<a href="https://www.revoblog.ro/alt-articol/">'
        '<span><img src="https://www.revoblog.ro/thumb.jpg"/></span>'
        '<span><span>Am găsit peste 30 de produse la același preț</span>'
        '</span></a></aside>'
    )
    for modules in (("boilerplate",), ("related-posts",),
                    ("related-posts", "boilerplate")):
        out = _apply(html, *modules)
        assert "Citește și" not in _text(out)
        assert "30 de produse" not in _text(out)
        assert "thumb.jpg" not in out
        assert "third paragraph" in _text(out)


def test_citeste_si_heading_plus_embedded_post():
    # APADOR-CH: p heading + WordPress embedded-post blockquote.
    html = PROSE + (
        "<p>Citește și:</p><div>"
        '<blockquote class="wp-embedded-content" data-secret="x">'
        '<p><a href="https://apador.org/alt/">Alt articol recomandat</a></p>'
        "</blockquote></div>"
    )
    out = _text(_apply(html, "boilerplate"))
    assert "Citește și" not in out
    assert "Alt articol" not in out
    assert "third paragraph" in out


def test_related_heading_over_prose_or_unlabelled_aside_kept():
    section = PROSE + "<p>Citește și:</p>" + PROSE
    assert "Citește și" in _text(_apply(section, "boilerplate"))
    aside = PROSE + (
        '<aside aria-label="Notă"><p>O notă lungă a autorului despre '
        'contextul articolului, cu <a href="https://x.ro/">un link</a> '
        'în mijlocul prozei.</p></aside>'
    )
    assert "Notă" not in _text(aside)  # label is not text
    assert "notă lungă" in _text(_apply(aside, "related-posts"))


def test_blog_feeds_wire_related_posts():
    import yaml

    with open("config/sites.yaml") as fh:
        sites = yaml.safe_load(fh)["sites"]
    for _name, site in sites.items():
        if site.get("category") in ("blogs", "local"):
            assert "related-posts" in site.get("removals", []), _name
            assert "boilerplate" in site.get("removals", []), _name


def test_gabriel_cafeaua_newsletter_and_disclaimer_tails():
    # Both disclaimer endings: verified-by-Gabriel (to 2026-11-30)
    # and auto-published (from 2026-12-01). The <hr/> between the
    # newsletter line and the disclaimer must not dangle.
    for ending in (
        ", și verificată de Gabriel înainte de publicare.",
        ". Edițiile se publică automat.",
    ):
        html = PROSE + (
            "<p>Dacă vrei „Cafeaua cu știri” direct pe email, în "
            "fiecare dimineață, abonează-te la newsletter din "
            "formularul de mai jos.</p><hr/>"
            "<p><em>Rubrica „Cafeaua cu știri” este documentată și "
            "scrisă cu ajutorul AI (Claude), pe baza surselor citate "
            f"la fiecare știre{ending}</em></p>"
        )
        out = _apply(html, "boilerplate")
        assert "formularul de mai jos" not in _text(out)
        assert "Rubrica" not in _text(out)
        assert "<hr" not in out
        assert "third paragraph" in _text(out)


def test_gabriel_regular_youtube_and_ai_tails():
    html = PROSE + (
        "<p>Dacă ți-a fost de folos, "
        "<a href='https://www.youtube.com/@GabrielUrsanVlog'>"
        "abonează-te la canalul meu de YouTube</a>: acolo explic "
        "simplu AI, tehnologie, investiții și crypto.</p>"
        "<p><em>Textul de mai sus este scris cu ajutorul AI "
        "(Claude), pe baza video-ului.</em></p>"
    )
    out = _text(_apply(html, "boilerplate"))
    assert "abonează-te" not in out
    assert "Textul de mai sus" not in out
    assert "third paragraph" in out


def test_gabriel_tail_phrases_in_mid_article_prose_kept():
    # An edition discussing newsletters: the exact sentences quoted
    # mid-article, with real prose after them, are content.
    html = (
        PROSE
        + "<p>Dacă vrei „Cafeaua cu știri” direct pe email, în "
          "fiecare dimineață, abonează-te la newsletter din "
          "formularul de mai jos.</p>"
        + PROSE + PROSE
    )
    assert "formularul de mai jos" in _text(_apply(html, "boilerplate"))


# ---- repeated boilerplate sweep (2026-12-24 audit) -------------------------


def test_pressone_donation_blockquote_and_related_cards():
    card = (
        "<div><div><a href='https://pressone.ro/alt-articol'>"
        "<h3>Alt articol recomandat cititorilor</h3></a>"
        "<p>Un rezumat suficient de lung al articolului recomandat, "
        "scris ca să umple cardul de recomandare din mijlocul textului.</p>"
        "</div></div>"
    )
    html = PROSE + card + (
        "<div><blockquote><p>Avem nevoie de ajutorul tău. Dacă aceste "
        "articole te ajută, cu o sumă mică pe lună ne poți ajuta și tu "
        "pe noi. <a href='https://pressone.ro/sustine'>Poți face "
        "diferența chiar acum cu un singur click! Îți mulțumim!</a>"
        "</p></blockquote></div>"
    ) + PROSE
    out = _apply(html, "donation-cta", "related-posts")
    assert "Avem nevoie de ajutorul" not in _text(out)
    assert "Alt articol recomandat" not in _text(out)
    assert "third paragraph" in _text(out)
    # A linked heading over a short note is a section, not a card.
    section = PROSE + (
        "<div><a href='https://pressone.ro/x'><h3>Secțiune</h3></a>"
        "<p>Notă scurtă.</p></div>"
    )
    assert "Secțiune" in _text(_apply(section, "related-posts"))


def test_snoop_donation_aside():
    html = PROSE + (
        "<aside><div>Susține Snoop</div><div>Nu avem patroni și nu "
        "primim bani de la partide! Dacă ai o companie, poți direcționa "
        "până la 20% din impozitul pe profit către Snoop.</div>"
        "<a href='https://snoop.ro/sustine'>REDIRECȚIONEAZĂ</a></aside>"
    ) + PROSE
    out = _text(_apply(html, "donation-cta"))
    assert "Susține Snoop" not in out
    assert "third paragraph" in out


def test_hacking_book_promo_keeps_sources():
    html = PROSE + PROSE + (
        "<p>What happens after you press Enter? The Hacking Book shows "
        "you what happens after you press Enter.</p>"
        "<p>“A textbook for newbies and a reference for vets.” "
        "Loyd Blankenship</p>"
        "<p>Order the paperback here (paid link): "
        "→ https://link.amazon/B0eAVADTC</p>"
        "<p><em>Sources:</em></p><p>Vendor advisory</p>"
    )
    out = _text(_apply(html, "course-promo"))
    assert "Hacking Book" not in out
    assert "link.amazon" not in out
    assert "Sources:" in out
    assert "Vendor advisory" in out


def test_malwarebytes_promo_variants():
    for tail in (
        "<hr/><p><strong>Scammers know more about you than you "
        "think.</strong></p><p>Malwarebytes Mobile Security protects "
        "you from phishing and scam texts.</p>",
        "<hr/><p><strong>Your name, address, and phone number may "
        "already be for sale.</strong></p><p>Malwarebytes Personal "
        "Data Remover finds them and gets your information removed."
        "</p><div><p><a href='https://malwarebytes.com/x'>"
        "SCAN NOW</a></p></div>",
    ):
        out = _apply(PROSE + tail, "product-promo")
        assert "Scammers know" not in _text(out)
        assert "SCAN NOW" not in _text(out)
        assert "third paragraph" in _text(out)


def test_digital_citizen_affiliate_price_block():
    html = PROSE + (
        "<div><div><div><span>Vezi prețul:</span></div>"
        "<div><a aria-label='Cumpără de la eMAG' "
        "href='https://l.profitshare.ro/l/1'><span>Cumpără</span></a>"
        "</div><div><a aria-label='Cumpără de la Garmin' "
        "href='https://www.dpbolvw.net/click-1'><span>Cumpără</span>"
        "</a></div></div></div>"
    ) + PROSE
    out = _text(_apply(html, "affiliate-price"))
    assert "Vezi prețul" not in out
    assert "third paragraph" in out
    # A price mentioned in prose stays.
    prose = PROSE + "<p>Vezi prețul: este mai mic decât anul trecut, "\
        "spune producătorul în comunicatul oficial de presă.</p>"
    assert "Vezi prețul" in _text(_apply(prose, "affiliate-price"))


def test_gabriel_investment_disclaimer_and_signoff():
    html = (
        PROSE
        + "<p><em>Nu e sfat de investiții. Aici doar povestim ce s-a "
          "întâmplat; decizia o iei tu, cu capul tău.</em></p>"
        + PROSE
        + "<p>Cam asta a fost cafeaua de azi, cu știri bune și rele. "
          "Ne vedem mâine cu o ediție nouă.</p>"
    )
    out = _text(_apply(html, "boilerplate"))
    assert "Nu e sfat de investiții" not in out
    assert "Ne vedem mâine" not in out
    assert "Cam asta a fost cafeaua de azi" in out


def test_boilerplate_sweep_wiring():
    import yaml

    with open("config/sites.yaml") as fh:
        sites = yaml.safe_load(fh)["sites"]
    assert "related-posts" in sites["pressone"]["removals"]
    assert "donation-cta" in sites["pressone"]["removals"]
    assert "donation-cta" in sites["snoop"]["removals"]
    assert "affiliate-price" in sites["digital-citizen"]["removals"]
