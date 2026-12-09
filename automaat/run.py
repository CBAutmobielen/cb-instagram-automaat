"""Hoofdprogramma: website controleren -> wachtrij -> carrousel + caption -> controles -> Instagram.

  python -m automaat.run --modus dagelijks   # geplande run (publiceert alleen als variabele PUBLICATIE=aan)
  python -m automaat.run --modus proef       # alles behalve publiceren (Instagram-container wordt wel getest)
  python -m automaat.run --modus live        # handmatig: nu publiceren (max. 1 per dag blijft gelden)
  python -m automaat.run --modus proef --auto 941609   # specifieke auto (ID = nummer achter in de URL)
"""
import argparse, json, os, re, shutil, sys, traceback
from datetime import timedelta
from . import config, db as dbm, klaar, site, content, content_v2, ai, caption, qa, hosting, fotokeuze, story
from .rapport import Rapport

sys.path.insert(0, os.path.join(config.ROOT, 'cb'))


def render(car):
    """Template v2 (cb/render_v2.py): zelfde huisstijl, beter leesbaar op mobiel."""
    import render as R1
    import render_v2 as V
    R1.IMG = os.path.join(config.WORK_DIR, 'fotos')
    c = dict(slug=car['id'], price=car['price'], photos=car['photos'], pos=car.get('pos', {}), v2=car['v2'])
    out = os.path.join(config.WORK_DIR, 'slides', car['id'])
    shutil.rmtree(out, ignore_errors=True)
    return V.render(c, out)


def render_met_herstel(car, R):
    """Rendert; bij afgekapte of te kleine tekst automatisch kortere (echte) alternatieven proberen."""
    for ronde in range(4):
        paden, issues = render(car)
        if not issues:
            return paden, []
        R.log(f'  render ronde {ronde + 1}: {len(issues)} tekstprobleem/-problemen, automatisch inkorten')
        v2 = car['v2']; aangepast = False
        if any('Uitrusting' in i for i in issues):
            kort = [o for o in v2['opties'] if len(o) <= 22 - ronde * 2]
            if kort and kort != v2['opties']:
                v2['opties'] = kort; aangepast = True
            if len(v2['optiekop']) > 24:
                v2['optiekop'] = v2['opties'][0] if v2['opties'] else 'Uitrusting'; aangepast = True
        if any('Cover' in i or 'Details' in i for i in issues):
            w = v2['ondertitel'].split()
            if len(w) > 2:
                v2['ondertitel'] = ' '.join(w[:-1]); aangepast = True
        if any('Specificaties' in i for i in issues) and len(v2['specs']) > 4:
            v2['specs'] = [x for x in v2['specs'] if len(str(x[1])) <= 18][:6]; aangepast = True
        if not aangepast:
            return paden, issues
    return paden, issues


def _basis(slug):
    return re.sub(r'-\d{5,}$', '', slug or '')


def koppel_nieuwe_ids(db, listing, R):
    """Sinds 13-11-2026 heeft de website andere nummers in de links (bv. ...-952652 werd ...-57375679).
    Zelfde auto, nieuw ID: neem het oude record (status, Instagram-gegevens, geschiedenis) over onder het
    nieuwe ID, zodat al geposte auto's niet als nieuw gezien worden en de wachtrij behouden blijft."""
    vt = db['voertuigen']
    weg = [vid for vid in vt if vid not in listing and _basis(vt[vid].get('slug'))]
    for nid, it in listing.items():
        b = _basis(it['slug'])
        oud = [vid for vid in weg if _basis(vt[vid]['slug']) == b]
        if len(oud) > 1:
            # meerdere oude auto's met dezelfde naam: alleen de laatst geziene telt, mits eenduidig
            laatst = max(vt[x].get('laatst_gezien') or '' for x in oud)
            oud = [x for x in oud if (vt[x].get('laatst_gezien') or '') == laatst]
        zelfde = [x for x, y in listing.items() if _basis(y['slug']) == b]
        if len(oud) != 1 or len(zelfde) != 1:
            continue                                   # niet eenduidig: niets aanpassen
        oid = oud[0]; v = vt[oid]
        huidig = vt.get(nid)
        if huidig and (huidig.get('instagram_post_id') or huidig.get('story_datum')
                       or huidig['status'] not in ('niet_klaar', 'bestaand')):
            continue                                   # nieuw record is al echt in gebruik
        # 'verkocht' (alleen door de wissel uit de wachtrij gehaald) mag blijven: de verkoopklaar-controle
        # bekijkt zulke auto's opnieuw en zet ze terug in de wachtrij als prijs en foto's er staan.
        v['beschikbaar'] = it['beschikbaar']
        v.setdefault('vorige_ids', []).append(oid)
        v['id'] = nid
        dbm.wijziging(v, 'url', v['url'], it['url'])
        v['slug'], v['url'] = it['slug'], it['url']
        vt[nid] = v; del vt[oid]; weg.remove(oid)
        R.log(f"nieuw websitenummer: {v['titel']} ({oid} -> {nid}), status {v['status']}")


def sync(db, listing, R):
    koppel_nieuwe_ids(db, listing, R)
    eerste = not db['baseline_gedaan']
    R.op_site = len(listing)
    R.beschikbaar = sum(1 for x in listing.values() if x['beschikbaar'])
    for vid, it in listing.items():
        v = db['voertuigen'].get(vid)
        titel = it.get('titel') or it['tekst'][:80]
        if v is None:
            # Nieuw op de site. Of hij 'nieuw voor Instagram' is, beslist de verkoopklaar-controle
            # (klaar.py): pas met vraagprijs EN echte foto's gaat hij de wachtrij in.
            v = dbm.nieuw_voertuig(vid, it['slug'], it['url'], titel, it['prijs'], it['km'],
                                   'bestaand' if eerste else 'niet_klaar')
            v['beschikbaar'] = it['beschikbaar']
            if not eerste:
                v['niet_klaar_reden'] = 'nog niet beoordeeld'
                R.log(f'op de site verschenen: {titel}')
            db['voertuigen'][vid] = v
            continue
        v['laatst_gezien'] = config.vandaag()
        if it.get('titel') and v['titel'] != it['titel'] and not v.get('instagram_post_id'):
            v['titel'] = it['titel']
        if it['slug'] != v['slug']:
            dbm.wijziging(v, 'url', v['url'], it['url']); v['slug'], v['url'] = it['slug'], it['url']
        for veld, nieuw in (('prijs', it['prijs']), ('kilometerstand', it['km'])):
            if nieuw and v.get(veld) and nieuw != v[veld]:
                dbm.wijziging(v, veld, v[veld], nieuw)
                R.wijzigingen.append(f"{v['titel']}: {veld} {v[veld]} -> {nieuw}")
            if nieuw:
                v[veld] = nieuw
        if v['beschikbaar'] and not it['beschikbaar']:
            v['beschikbaar'] = False
            if v['status'] == 'wachtrij':
                v['status'] = 'verkocht'; R.verkocht.append(v['titel']); R.log(f"VERKOCHT (uit wachtrij): {v['titel']}")
        elif not v['beschikbaar'] and it['beschikbaar']:
            v['beschikbaar'] = True        # weer met prijs: de verkoopklaar-controle beslist over de wachtrij
    for vid, v in db['voertuigen'].items():
        if vid not in listing and v['beschikbaar']:
            v['beschikbaar'] = False
            if v['status'] == 'wachtrij':
                v['status'] = 'verkocht'; R.verkocht.append(v['titel']); R.log(f"VERWIJDERD van site (uit wachtrij): {v['titel']}")
    if eerste:
        db['baseline_gedaan'] = True
        R.log(f'Eerste run: {len(listing)} bestaande auto\'s vastgelegd als "bestaand". Auto\'s die nu al verkoopklaar '
              'zijn worden niet automatisch gepost; de rest volgt zodra hij verkoopklaar is.')


def publicatiedagen(start, n):
    """De eerstvolgende n publicatiedagen vanaf start (inclusief)."""
    dagen, d = [], start
    while len(dagen) < n:
        if d.weekday() in config.PUBLICATIE_DAGEN:
            dagen.append(d)
        d += timedelta(days=1)
    return dagen


def plan(db, vandaag_klaar):
    start = config.nu().date() + timedelta(days=1 if vandaag_klaar else 0)
    per = max(config.POSTS_PER_DAG, 1)
    q = dbm.wachtrij(db)
    dagen = publicatiedagen(start, len(q) // per + 1)
    for i, v in enumerate(q):
        v['gepland'] = dagen[i // per].isoformat()


def herstel_bezig(db, ig, R):
    """Een vorige run is midden in het publiceren gestopt: eerst op Instagram kijken of de post bestaat."""
    bezig = [v for v in db['voertuigen'].values() if v['status'] == 'bezig']
    if not bezig:
        return
    recent = ig.recente_posts() if ig else None
    for v in bezig:
        hit = next((m for m in (recent or []) if v['slug'] in (m.get('caption') or '') or f"Ref. {v['id']}" in (m.get('caption') or '')), None)
        if hit:
            v.update(status='gepubliceerd', instagram_post_id=hit['id'], instagram_permalink=hit.get('permalink'),
                     gepubliceerd_op=v.get('gepubliceerd_op') or hit.get('timestamp', config.vandaag()))
            R.log(f"herstel: {v['titel']} bleek al gepubliceerd ({hit.get('permalink')})")
        elif recent is not None:
            v['status'] = 'wachtrij'; R.log(f"herstel: {v['titel']} niet op Instagram gevonden, terug in wachtrij")


def verwerk(v, listing, db, ig, R, publiceren, proef):
    """Eén auto volledig afhandelen. Geeft True bij succes."""
    R.log(f"--- {v['titel']} (ID {v['id']}) ---")
    vers = site.voertuig(v['slug'])
    v['titel'], v['bouwjaar'] = vers['title'] or v['titel'], vers['table'].get('Bouwjaar')
    v['prijs'] = vers['prijs'] or v['prijs']
    if len(vers['fotos']) < config.MIN_FOTOS:
        v['status'] = 'niet_klaar'; v['niet_klaar_reden'] = f"nog geen echte foto's ({len(vers['fotos'])} foto's)"
        R.waarschuwing(f"{v['titel']}: te weinig echte foto's ({len(vers['fotos'])}); terug naar 'nog niet verkoopklaar', "
                       'wordt bij de volgende controle opnieuw bekeken')
        return False
    fotodir = os.path.join(config.WORK_DIR, 'fotos', v['id'])
    shutil.rmtree(fotodir, ignore_errors=True)
    site.download_fotos(vers, fotodir)

    car = content.concept(vers)
    nieuw = (config.nu().date() - __import__('datetime').date.fromisoformat(v['ontdekt'])).days <= config.NIEUW_DAGEN
    car['v2'] = content_v2.maak_v2(vers, nieuw=nieuw)
    car['options'] = car['v2']['opties']
    notities, labels = fotokeuze.kies(car, vers, fotodir)        # gratis beeldherkenning
    for n in notities + (ai.verrijk(car, vers, fotodir) if config.ANTHROPIC_API_KEY else []):
        R.log('  ' + n)
    fouten = qa.fotos_herkomst(car, vers, fotodir)
    if fouten:   # eerst foto's in orde, anders niet eens renderen
        paden, issues = [], []
    else:
        paden, issues = render_met_herstel(car, R)
        fouten += qa.slides(paden, issues)
        fouten += qa.fotokwaliteit(car, fotodir)
        fouten += qa.cover_voorkant(car)
    fouten += qa.site_actueel(car, vers, listing.get(v['id']))
    story_png = None
    if config.STORY and paden:
        try:
            story_png, s_issues = story.maak(car, os.path.join(config.WORK_DIR, 'story', v['id'], 'story.png'))
            s_fouten = story.controleer(story_png, s_issues)
            if s_fouten:
                for f in s_fouten:
                    R.waarschuwing(f"{car['site_title']}: {f} (story wordt overgeslagen, post gaat wel door)")
                story_png = None
        except Exception as e:
            R.waarschuwing(f"{car['site_title']}: story maken mislukt ({e}); post gaat wel door")
            story_png = None
    gebruikt = [x.get('opener') for x in sorted(db['voertuigen'].values(), key=lambda x: x.get('gepubliceerd_op') or '')
                if x.get('opener')][-6:]
    tekst, opener = content_v2.caption(vers, car['v2'], gebruikt)
    fouten += caption.controleer(tekst, car, vers)
    fouten += qa.inhoud(car, tekst)
    if paden:
        fouten += qa.instagram_eisen(paden, tekst)
    recent = None
    if ig:
        recent = ig.recente_posts()
    if not proef:
        fouten += qa.dubbel(car, db, recent)
    v['afbeeldingen_status'] = 'OK' if not any('slide' in f.lower() or 'foto' in f.lower() or 'tekst' in f.lower() for f in fouten) else 'fout'
    v['caption_status'] = 'OK' if not any('caption' in f for f in fouten) else 'fout'

    # altijd een kopie voor controle (GitHub-artefact)
    proefmap = os.path.join(config.WORK_DIR, 'uitvoer', f"{v['id']} {car['site_title']}")
    shutil.rmtree(proefmap, ignore_errors=True); os.makedirs(proefmap, exist_ok=True)
    jpgs = hosting.naar_jpeg(paden, proefmap) if paden else []
    open(os.path.join(proefmap, 'caption.txt'), 'w', encoding='utf-8').write(tekst)
    if story_png:
        hosting.naar_jpeg([story_png], proefmap, 'story')
    if labels:
        fotokeuze.contactsheet(fotodir, labels, car['photos'], os.path.join(proefmap, 'fotoherkenning.jpg'), car.get('_voorkant'))
        if proef and config.GITHUB_REPOSITORY:   # ook bij fouten: fotoherkenning zichtbaar in de repository
            os.makedirs(os.path.join(config.ROOT, 'proef', v['id']), exist_ok=True)
            shutil.copy(os.path.join(proefmap, 'fotoherkenning.jpg'), os.path.join(config.ROOT, 'proef', v['id'], 'fotoherkenning.jpg'))
    json.dump({k: car[k] for k in car if k not in ('optie_kandidaten',)}, open(os.path.join(proefmap, 'carrousel.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)

    if fouten:
        for f in fouten:
            R.fout(f"{car['site_title']}: {f}"); dbm.fout(v, f)
        if not proef:
            v['pogingen'] += 1
            if v['pogingen'] >= config.MAX_POGINGEN:
                v['status'] = 'fout'; R.fout(f"{car['site_title']}: {config.MAX_POGINGEN}x mislukt, uit de automatische wachtrij gehaald")
        return False
    R.log(f'  alle controles geslaagd ({len(paden)} slides, caption {len(tekst)} tekens)')

    if proef:
        R.proef = f"**{car['site_title']}** ({car['price']}): 5 slides en caption gemaakt, alle controles geslaagd."
        if config.GITHUB_REPOSITORY:
            doel = os.path.join(config.ROOT, 'proef', v['id'])
            shutil.rmtree(doel, ignore_errors=True)
            pj = hosting.naar_jpeg(paden, doel)
            sj = hosting.naar_jpeg([story_png], doel, 'story') if story_png else []
            open(os.path.join(doel, 'caption.txt'), 'w', encoding='utf-8').write(tekst)
            json.dump({k: vers[k] for k in ('title', 'prijs', 'table', 'bijzondere_opties', 'opties')},
                      open(os.path.join(doel, 'websitedata.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            if labels:
                fotokeuze.contactsheet(fotodir, labels, car['photos'], os.path.join(doel, 'fotoherkenning.jpg'), car.get('_voorkant'))
            R.proef += f" Bekijk de slides in de map `proef/{v['id']}/`."
        if ig and config.GITHUB_REPOSITORY:
            sha = hosting.commit_push(f"proef: slides {car['site_title']}", [doel])
            urls = hosting.publiceer_beelden(pj + sj, sha)
            cid = ig.maak_carrousel(urls[:len(pj)], tekst)
            if sj:
                scid = ig.maak_story(urls[-1])
                R.proef += f" Story-container `{scid}` ook goedgekeurd (niet geplaatst)."
            R.proef += (f" Instagram-koppeling getest: carrousel-container `{cid}` aangemaakt en goedgekeurd door Instagram"
                        f" (status FINISHED). **Niet gepubliceerd**; de container vervalt automatisch na 24 uur.")
            R.log(f'  proef: Instagram-container {cid} OK, niet gepubliceerd')
        return True

    if not publiceren:
        R.log('  publiceren staat UIT (variabele PUBLICATIE): slides gemaakt maar niet geplaatst')
        R.proef = f"**{car['site_title']}** zou vandaag gepubliceerd worden; publiceren staat uit."
        return True

    # --- live publiceren ---
    doel = os.path.join(config.PUBLISH_DIR, v['id'])
    shutil.rmtree(doel, ignore_errors=True)
    pj = hosting.naar_jpeg(paden, doel)
    sj = hosting.naar_jpeg([story_png], doel, 'story') if story_png else []
    open(os.path.join(doel, 'caption.txt'), 'w', encoding='utf-8').write(tekst)
    v['status'] = 'bezig'; v['gepubliceerd_op'] = config.nu().strftime('%Y-%m-%d %H:%M')
    dbm.bewaar(db)
    sha = hosting.commit_push(f"publicatie gestart: {car['site_title']}", [doel, config.DB_PATH])
    urls = hosting.publiceer_beelden(pj + sj, sha)
    cid = ig.maak_carrousel(urls[:len(pj)], tekst)
    # allerlaatste controle vlak voor publiceren: is de auto nog niet op Instagram gezet?
    dub = qa.dubbel(car, {'voertuigen': {}}, ig.recente_posts(25))
    if dub:
        raise RuntimeError('; '.join(dub))
    mid, link = ig.publiceer(cid)
    v.update(status='gepubliceerd', instagram_post_id=mid, instagram_permalink=link, opener=opener,
             gepubliceerd_op=config.nu().strftime('%Y-%m-%d %H:%M'), gepland=None)
    try:
        nc = ig.controleer_post(mid, len(paden), car['id'])
        if nc:
            R.waarschuwing(f"{car['site_title']}: nacontrole na publicatie: {nc}")
        else:
            R.log('  nacontrole: post staat online met alle slides en de juiste caption')
    except Exception as e:
        R.waarschuwing(f"{car['site_title']}: nacontrole niet gelukt ({e})")
    R.gepubliceerd = f"[{car['site_title']}]({link or v['url']})"
    R.log(f'  GEPUBLICEERD op Instagram: {link or mid}')
    if sj:
        try:   # story is een extraatje: mislukt hij, dan blijft de post gewoon staan
            dbm.bewaar(db)
            sid, _ = ig.publiceer(ig.maak_story(urls[-1]))
            v['instagram_story_id'] = sid
            R.gepubliceerd += ' + story'
            R.log(f'  story geplaatst ({sid})')
        except Exception as e:
            R.waarschuwing(f"{car['site_title']}: story plaatsen mislukt ({e}); de post staat wel online")
    return True


def story_voor(vid, it, doelmap):
    """Maakt de 'Nieuw binnen'-story (1080x1920) voor één auto in doelmap. Publiceert niets."""
    import asyncio
    import render as R1
    from . import story_v2
    R1.IMG = os.path.join(config.WORK_DIR, 'fotos')
    os.makedirs(doelmap, exist_ok=True)
    vers = site.voertuig(it['slug'])
    fotodir = os.path.join(config.WORK_DIR, 'fotos', vid)
    shutil.rmtree(fotodir, ignore_errors=True)
    site.download_fotos(vers, fotodir)
    car = content.concept(vers)
    car['v2'] = content_v2.maak_v2(vers, nieuw=True)
    notities, labels = fotokeuze.kies(car, vers, fotodir)
    try:   # overzicht van alle foto's met nummers, om een extra foto te kunnen kiezen
        if labels:
            fotokeuze.contactsheet(fotodir, labels, car['photos'], os.path.join(doelmap, vid + '_fotos.jpg'))
    except Exception as e:
        print('fotoverzicht mislukt:', e)
    # Vaste regel (Christian, 16-11-2026): de story gebruikt ALTIJD de eerste foto van de advertentie.
    if os.path.exists(os.path.join(fotodir, '01.jpg')):
        car['photos']['hero'] = '01'
        fout = []
    else:
        fout = ['eerste foto van de advertentie niet gevonden']
    # Hoogtepunten die Christian zelf opgeeft (stories/hoogtepunten.json) gaan voor de automatische keuze
    eigen_pad = os.path.join(config.ROOT, 'stories', 'hoogtepunten.json')
    instelling = json.load(open(eigen_pad)).get(vid) if os.path.exists(eigen_pad) else None
    if isinstance(instelling, list):
        instelling = {'hoogtepunten': instelling}
    instelling = instelling or {}
    eigen = instelling.get('hoogtepunten')
    if eigen:
        car['v2']['opties'] = list(eigen) + [o for o in car['v2']['opties'] if o not in eigen]
        car['v2']['eigen_hoogtepunten'] = True
    c = dict(slug=vid, price=car['price'], photos=car['photos'], pos=car.get('pos', {}), v2=car['v2'])
    out = os.path.join(doelmap, vid + '.png')
    issues = asyncio.run(story_v2.render(c, out))
    # extra story-afbeeldingen met een andere foto van dezelfde advertentie (bv. achterkant), zelfde opmaak
    extra = []
    for k, ef in enumerate(instelling.get('extra_fotos', []), start=2):
        nr, label = (ef['foto'], ef.get('label')) if isinstance(ef, dict) else (ef, None)
        if not os.path.exists(os.path.join(fotodir, nr + '.jpg')):
            issues.append(f'extra foto {nr} niet gevonden'); continue
        c2 = dict(c, photos=dict(car['photos'], hero=nr), label=label)
        out2 = os.path.join(doelmap, f'{vid}_{k}.png')
        issues += asyncio.run(story_v2.render(c2, out2))
        extra.append(os.path.relpath(out2, config.ROOT))
    info = {'id': vid, 'titel': vers['title'], 'url': it['url'], 'prijs': car['price'], 'kern': car['v2']['kern'],
            'hoogtepunten': story_v2.hoogtepunten(car['v2']['opties'], 3, car['v2'].get('eigen_hoogtepunten')), 'cover': car['photos'].get('hero'),
            'problemen': fout + issues, 'notities': notities, 'png': os.path.relpath(out, config.ROOT),
            'extra_png': extra,
            'tekst': story_v2.tekst_ideeen(vers['title'], car['v2'], car['price']),
            'opties_site': vers.get('opties') or vers.get('features') or [], 'opties_v2': car['v2']['opties']}
    json.dump(info, open(os.path.join(doelmap, vid + '.json'), 'w'), ensure_ascii=False, indent=1)
    if info['problemen']:
        os.remove(out)          # nooit een story met fouten (bv. geen voorkant) aanbieden
    return info


def stories_overzicht(doelmap, infos):
    """README in de map van de dag: wat de mail-taak gebruikt en wat Christian op GitHub ziet."""
    datum = os.path.basename(doelmap)
    nieuw = {i['id'] for i in infos}
    import glob as _g
    eerder = [json.load(open(f)) for f in sorted(_g.glob(os.path.join(doelmap, '*.json')))]
    infos = list(infos) + [i for i in eerder if i.get('id') not in nieuw]   # eerdere runs van dezelfde dag behouden
    L = [f'# Stories {datum}', '']
    for i in infos:
        if i['problemen']:
            L += [f"## {i['titel']} (NIET gemaakt)", '', '- ' + '; '.join(i['problemen']), '']
            continue
        raw = f"https://raw.githubusercontent.com/{config.GITHUB_REPOSITORY}/main/{i['png']}"
        L += [f"## {i['titel']}", '', f"- Prijs: {i['prijs']} · {' · '.join(i['kern'])}",
              f"- Link voor de linksticker: {i['url']}", f'- Afbeelding: {raw}'] + [
              f"- Afbeelding {n}: https://raw.githubusercontent.com/{config.GITHUB_REPOSITORY}/main/{e}" for n, e in enumerate(i.get('extra_png', []), start=2)] + [
              '', '**Tekstideeën voor in je verhaal:**', '']
        for t in i.get('tekst', []):
            L += ['```', t, '```', '']
        L += [f'![story]({os.path.basename(i["png"])})', '']
    open(os.path.join(doelmap, 'README.md'), 'w', encoding='utf-8').write('\n'.join(L))


def maak_story(auto=None):
    """Handmatig: stories maken voor één of meer auto's (voertuig-ID's met komma's, of zoektekst zoals 'fiat 500').
    Resultaat: stories/<datum>/<id>.png"""
    delen = [x.strip() for x in (auto or '').split(',') if x.strip()]
    db0 = dbm.laad()
    if delen and all(x in db0['voertuigen'] for x in delen):
        # bekende auto's: direct via hun eigen pagina, zonder de (soms haperende) aanbodpagina
        listing = {x: {'slug': db0['voertuigen'][x]['slug'], 'url': db0['voertuigen'][x]['url']} for x in delen}
    else:
        listing = site.aanbod()
    if delen and all(x in listing for x in delen):
        ids = delen
    else:
        zoek = (auto or '').lower().split()
        ids = [vid for vid, it in listing.items() if it['beschikbaar'] and all(w in (it.get('titel') or it['slug']).lower() for w in zoek)]
    print('story voor:', ids, flush=True)
    doelmap = os.path.join(config.ROOT, 'stories', config.vandaag())
    db = dbm.laad()

    class _Log:
        def log(self, m): print(m, flush=True)
    koppel_nieuwe_ids(db, listing, _Log())
    infos = []
    for vid in ids:
        info = story_voor(vid, listing[vid], doelmap); infos.append(info)
        v = db['voertuigen'].get(vid)
        if v and not info['problemen']:
            v['story_datum'] = config.vandaag()
            if v['status'] == 'wachtrij':
                v['status'] = 'story_gemaakt'
        print(json.dumps(info, ensure_ascii=False)[:400], flush=True)
    stories_overzicht(doelmap, infos)
    dbm.bewaar(db)
    return 0


def covertest():
    """Controle zonder publiceren: welke foto's zou de automaat kiezen voor IEDERE beschikbare auto op de site?
    Maakt proef/covertest.jpg: per auto een rij met cover, specs, uitrusting, details (3) en contact."""
    from PIL import Image, ImageDraw
    listing = site.aanbod()
    ROLV = ['hero', 'specs', 'options', 'd1', 'd2', 'd3', 'contact']
    rijen, ruw = [], []
    for vid, it in listing.items():
        if not it['beschikbaar']:
            continue
        try:
            vers = site.voertuig(it['slug'])
            fotodir = os.path.join(config.WORK_DIR, 'fotos', vid)
            shutil.rmtree(fotodir, ignore_errors=True)
            site.download_fotos(vers, fotodir)
            car = content.concept(vers)
            car['v2'] = content_v2.maak_v2(vers, nieuw=False)
            notities, labels = fotokeuze.kies(car, vers, fotodir)
            fout = qa.cover_voorkant(car)
            info = f"{vers['title'][:48]} | cover {car['photos'].get('hero')} voorkant {car.get('cover_voorkant')} hele auto {car.get('cover_heel')}"
            rijen.append((info, [os.path.join(fotodir, car['photos'][r] + '.jpg') for r in ROLV], 'GEBLOKKEERD' if fout else 'OK'))
            print(vid, info, rijen[-1][2], '|', notities[-1], flush=True)
            ruw.append(f"{vid} {vers['title'][:30]} cover={car['photos'].get('hero')} | " + ' '.join(
                f"{nr}:v{x[0]:.2f}/a{x[1]:.2f}/z{x[2]:.2f}" for nr, x in sorted(fotokeuze.RUW.items()) if nr in ('01','02','03','04','05','07','08')))
            fotokeuze.RUW.clear()
        except Exception as e:
            print(vid, 'fout:', e, flush=True)
    w, h = 220, 165
    sheet = Image.new('RGB', (len(ROLV) * w, len(rijen) * (h + 24)), (12, 14, 18))
    d = ImageDraw.Draw(sheet)
    for i, (info, paden, st) in enumerate(rijen):
        y = i * (h + 24)
        d.text((4, y + 6), info + '   ' + st, fill=(80, 200, 120) if st == 'OK' else (235, 91, 40))
        for k, p in enumerate(paden):
            im = Image.open(p).convert('RGB'); im.thumbnail((w - 4, h))
            sheet.paste(im, (k * w, y + 22))
    os.makedirs(os.path.join(config.ROOT, 'proef'), exist_ok=True)
    sheet.save(os.path.join(config.ROOT, 'proef', 'covertest.jpg'), quality=85)
    open(os.path.join(config.ROOT, 'proef', 'covertest.txt'), 'w').write('\n'.join(ruw) + '\n')
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--modus', choices=['dagelijks', 'proef', 'live', 'covertest', 'story'], default='proef')
    ap.add_argument('--auto', default='', help='voertuig-ID (nummer achter in de URL) om te forceren')
    ap.add_argument('--negeer-tijd', action='store_true')
    a = ap.parse_args()

    if a.modus == 'covertest':
        return covertest()
    if a.modus == 'story':
        return maak_story(a.auto)
    # 10-11-2026: op verzoek van Christian GESTOPT met automatisch posten op Instagram.
    # Dinsdag/vrijdag worden nu stories gemaakt en gemaild (zie stories_mailen). Alleen handmatig 'live' post nog.
    publicatie_aan = not config.STORIES and os.environ.get('PUBLICATIE', '').strip().lower() == 'aan'
    proef = a.modus == 'proef'
    publiceren = a.modus == 'live' or (a.modus == 'dagelijks' and publicatie_aan)
    R = Rapport(a.modus + ('' if a.modus != 'dagelijks' else (' (publiceren AAN)' if publicatie_aan else ' (publiceren UIT)')))
    db = dbm.laad()

    if a.modus == 'dagelijks' and not a.negeer_tijd:
        # GitHub start om 06:00 én 07:00 UTC (zomer- en wintertijd). Alleen de run vanaf 08:00 NL-tijd telt.
        if config.nu().hour < config.PUBLICATIE_UUR:
            print(f'Het is {config.nu():%H:%M} in Nederland, nog geen {config.PUBLICATIE_UUR}:00. Niets gedaan.'); return 0
        if any(r.get('modus') == 'dagelijks' and r.get('datum') == config.vandaag() and not r.get('fouten') for r in db['runs']):
            print('Dagelijkse run is vandaag al zonder fouten uitgevoerd. Niets gedaan.'); return 0

    ig = None
    try:
        if config.IG_TOKEN_SECRET and config.IG_USER_ID:
            from .instagram import Instagram
            ig = Instagram()
            info = ig.verbind()
            R.log(f"Instagram verbonden: @{info.get('username')} | token: {ig.vernieuw_token()}")
            lim = ig.limiet()
            if lim:
                R.log(f"Instagram publicatielimiet: {lim.get('quota_usage')} van {lim.get('config', {}).get('quota_total')} gebruikt (24 uur)")
        elif publiceren:
            R.fout('Instagram is nog niet gekoppeld (secrets IG_ACCESS_TOKEN / IG_USER_ID ontbreken): niets gepubliceerd')
            publiceren = False
        else:
            R.waarschuwing('Instagram nog niet gekoppeld: alleen slides en caption gemaakt')
    except Exception as e:
        R.fout(f'Instagram-verbinding: {e}'); ig = None; publiceren = False

    try:
        herstel_bezig(db, ig, R)
        listing = site.aanbod()
        R.log(f'Website: {len(listing)} auto\'s gevonden, {sum(x["beschikbaar"] for x in listing.values())} beschikbaar')
        sync(db, listing, R)
        klaar.controleer_alle(db, listing, site, R)

        if a.auto:
            v = db['voertuigen'].get(a.auto)
            if not v or a.auto not in listing:
                raise RuntimeError(f'auto {a.auto} staat niet op de website')
            if not proef and v.get('instagram_post_id'):
                raise RuntimeError(f"auto {a.auto} is al gepubliceerd ({v['instagram_permalink']})")
            kandidaten = [v]
        else:
            # Geen automatische 'verlopen' meer: een verkoopklare auto blijft in de wachtrij tot hij gepost
            # of verkocht is. Wel een waarschuwing als de wachtrij te lang wordt.
            q = dbm.wachtrij(db)
            if len(q) > config.WACHTRIJ_WAARSCHUWING:
                R.waarschuwing(f"{len(q)} auto's in de wachtrij; met de huidige publicatiedagen duurt het even voor "
                               'de laatste aan de beurt is (verkochte auto\'s gaan er vanzelf uit)')
            kandidaten = dbm.wachtrij(db)
            if proef and not kandidaten:
                kandidaten = [v for v in db['voertuigen'].values() if v['beschikbaar']][:1]
                if kandidaten:
                    R.log(f"Wachtrij leeg: proef met bestaande auto {kandidaten[0]['titel']}")

        al = len(dbm.vandaag_gepubliceerd(db))
        if not proef and not a.auto and config.nu().weekday() not in config.PUBLICATIE_DAGEN:
            dagen = ', '.join(config.DAGNAMEN[i] for i in config.PUBLICATIE_DAGEN)
            R.log(f'Vandaag is geen publicatiedag (publicatiedagen: {dagen}). Website gecontroleerd, wachtrij bijgewerkt.')
            kandidaten = []
        elif not proef and al >= config.POSTS_PER_DAG:
            R.log(f'Vandaag is al {al} auto gepubliceerd; maximum {config.POSTS_PER_DAG} per dag. Overige blijven in de wachtrij.')
            kandidaten = []
        if a.modus == 'dagelijks' and config.STORIES:
            # Sinds 10-11-2026: GEEN Instagram-posts meer. Op publicatiedagen een story per nieuwe, verkoopklare auto;
            # die worden daarna naar info@cbautomobielen.nl gemaild en door Christian zelf in zijn verhaal gezet.
            if kandidaten:
                doelmap = os.path.join(config.ROOT, 'stories', config.vandaag())
                infos = []
                for v in kandidaten[:6]:
                    try:
                        info = story_voor(v['id'], listing[v['id']], doelmap); infos.append(info)
                        if info['problemen']:
                            R.waarschuwing(f"story {v['titel']} niet gemaakt: {'; '.join(info['problemen'])}")
                        else:
                            v['status'] = 'story_gemaakt'; v['story_datum'] = config.vandaag()
                            R.log(f"STORY gemaakt: {v['titel']} -> {info['png']}")
                    except Exception as e:
                        R.fout(f"story {v['titel']}: {e}"); traceback.print_exc()
                stories_overzicht(doelmap, infos)
                R.gepubliceerd = ', '.join(i['titel'] for i in infos if not i['problemen']) + ' (story gemaakt, niet gepost)'
            else:
                R.log('Geen nieuwe auto\'s: vandaag geen stories.')
            kandidaten = []
        if not kandidaten:
            R.log('Geen nieuwe auto\'s om te publiceren.')
        gelukt = False
        for v in kandidaten[:3]:
            try:
                if verwerk(v, listing, db, ig, R, publiceren, proef):
                    gelukt = True; break
            except Exception as e:
                R.fout(f"{v['titel']}: {e}"); dbm.fout(v, e)
                traceback.print_exc()
                if v['status'] == 'bezig':
                    # publicatie onderbroken: volgende run controleert eerst Instagram (geen dubbele post)
                    pass
                elif not proef:
                    v['pogingen'] += 1
                    if v['pogingen'] >= config.MAX_POGINGEN:
                        v['status'] = 'fout'
            dbm.bewaar(db)
        plan(db, bool(dbm.vandaag_gepubliceerd(db)))
    except site.SiteFout as e:
        R.fout(f'Website: {e}')
    except Exception as e:
        R.fout(f'Onverwachte fout: {e}'); traceback.print_exc()

    db['runs'].append({'datum': config.vandaag(), 'tijd': config.nu().strftime('%H:%M'), 'modus': a.modus,
                       'nieuw': len(R.nieuw), 'gepubliceerd': R.gepubliceerd, 'fouten': R.fouten[:10]})
    dbm.bewaar(db)
    R.schrijf(db)
    return 1 if R.fouten else 0


if __name__ == '__main__':
    sys.exit(main())
