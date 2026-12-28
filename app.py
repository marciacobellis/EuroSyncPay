"""EuroSync Pay: progetto didattico. Account reali, denaro simulato."""
import os, secrets, smtplib, ssl
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.message import EmailMessage
from html import escape
from urllib.parse import urlsplit
from itsdangerous import URLSafeTimedSerializer, BadData
from types import SimpleNamespace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from flask import Flask, render_template, request, session, redirect, url_for, flash, abort
from sqlalchemy import create_engine, MetaData, Table, Column, Integer, String, DateTime, select, insert, update, func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
import segno

online = bool(os.environ.get("VERCEL"))
url = os.environ.get("DATABASE_URL", "sqlite:///eurosync.db")
if online and url.startswith("sqlite"):
    raise RuntimeError("Collega un database Postgres (DATABASE_URL)")
for prefisso in ("postgres://", "postgresql://"):
    if url.startswith(prefisso):
        url = "postgresql+psycopg://" + url[len(prefisso):]

app = Flask(__name__, static_folder="public", static_url_path="")
app.secret_key = os.environ["SECRET_KEY"] if online else "solo-locale"
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=online)
app.wsgi_app = ProxyFix(app.wsgi_app)

db = create_engine(url, pool_pre_ping=True)
meta = MetaData()
U = Table("utenti", meta, Column("id", Integer, primary_key=True), Column("email", String(120), unique=True),
          Column("password", String(300)), Column("ruolo", String(10)), Column("nome", String(60)),
          Column("wallet", Integer, default=0))
P = Table("parcelle", meta, Column("id", Integer, primary_key=True), Column("azienda", Integer),
          Column("cliente", String(120)), Column("descr", String(80)), Column("totale", Integer),
          Column("digitale", Integer), Column("sepa", Integer), Column("sconto", Integer, default=0),
          Column("stato", String(20), default="da pagare"))
PI = Table("piva", meta, Column("utente", Integer, primary_key=True), Column("numero", String(11)))
PR = Table("profili", meta, Column("utente", Integer, primary_key=True), Column("tipo", String(10), primary_key=True),
           Column("cf", String(16)), Column("indirizzo", String(120)), Column("telefono", String(20)),
           Column("iban", String(34)), Column("colore", String(10)))
M = Table("movimenti", meta, Column("id", Integer, primary_key=True), Column("utente", Integer), Column("conto", String(10)),
          Column("importo", Integer), Column("descr", String(120)), Column("metodo", String(40)), Column("quando", DateTime))
V = Table("visti", meta, Column("utente", Integer, primary_key=True), Column("ruolo", String(10), primary_key=True), Column("ultimo", Integer))
BU = Table("budget", meta, Column("utente", Integer, primary_key=True), Column("limite", Integer))
D = Table("divisioni", meta, Column("id", Integer, primary_key=True), Column("da", Integer), Column("a", String(120)),
          Column("parcella", Integer), Column("importo", Integer), Column("stato", String(12)))
B = Table("buoni", meta, Column("id", Integer, primary_key=True), Column("utente", Integer), Column("partner", String(40)),
          Column("importo", Integer), Column("codice", String(8), unique=True), Column("stato", String(10)))
meta.create_all(db)
# partner di fantasia: nome, icona, colore, categorie, etichetta
PARTNER = [("SpesaVerde", "🥦", "#4a9b3f", "spesa sponsorizzati", "Usa Wallet"), ("Orto in Casa", "🥕", "#c96a12", "spesa", "Usa Wallet"),
           ("Mercato Blu", "🛒", "#2563a8", "spesa sponsorizzati", "Usa Wallet"), ("GeloBuono", "❄️", "#3b4a8c", "spesa", "Usa Wallet"),
           ("PedalFood", "🚲", "#0f9d93", "locali sponsorizzati", "Usa Wallet"), ("Caffè Aurora", "☕", "#8a5a2b", "locali", "Usa Wallet"),
           ("Mani Unite", "🤝", "#d99a0b", "associazioni salute", "Donazione Bonus") ]


def muovi(c, utente_id, conto, importo, descr, metodo):
    c.execute(insert(M).values(utente=utente_id, conto=conto, importo=importo, descr=descr, metodo=metodo,
                               quando=datetime.now(timezone.utc).replace(tzinfo=None)))


def saldo(c, utente_id, conto):
    return c.execute(select(func.coalesce(func.sum(M.c.importo), 0)).where(M.c.utente == utente_id, M.c.conto == conto)).scalar()


def blocca(c, utente_id):  # evita due spese contemporanee dello stesso saldo
    c.execute(update(U).where(U.c.id == utente_id).values(wallet=U.c.wallet))


with db.begin() as c:  # una volta sola: porta sul conto le parcelle già incassate
    if not c.execute(select(M.c.id).limit(1)).first():
        for r in c.execute(select(P).where(P.c.stato != "da pagare")).all():
            muovi(c, r.azienda, "azienda", r.digitale + (r.sepa if r.stato == "pagata" else 0),
                  f"Incasso Parcella n. {r.id}", "QR Code / Carta")
COLORI = ["smeraldo", "notte", "viola", "rubino", "oro"]

# Account personale per entrambe le aree: la password sta solo nelle variabili d'ambiente
ADMIN = os.environ.get("ADMIN_EMAIL", "").strip().lower()


def crea_admin():
    pw = os.environ.get("ADMIN_PASSWORD")
    if not pw or not ADMIN:
        return
    dati = dict(password=generate_password_hash(pw, method="pbkdf2"), ruolo="entrambi")
    try:
        with db.begin() as c:
            # disattiva un eventuale vecchio account admin con un'altra email
            c.execute(update(U).where(U.c.ruolo == "entrambi", U.c.email != ADMIN).values(password="!"))
            if not c.execute(update(U).where(U.c.email == ADMIN).values(**dati)).rowcount:
                c.execute(insert(U).values(email=ADMIN, nome=os.environ.get("ADMIN_NAME", "Marco Iacobellis"), wallet=0, **dati))
    except IntegrityError:
        pass  # creato nello stesso momento da un'altra istanza


crea_admin()


def centesimi(t):
    try:
        v = Decimal(t.strip().replace(",", "."))
        if v.is_finite() and 0 < v <= 1_000_000:
            return int((v * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except InvalidOperation:
        pass
    return 0


def bonus(c):
    return int(Decimal(c).scaleb(-2).quantize(Decimal(1), ROUND_HALF_UP))


@app.template_filter("euro")
def euro(c):
    return f"{c / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def utente():
    if "uid" not in session:
        return None
    with db.connect() as c:
        r = c.execute(select(U).where(U.c.id == session["uid"])).first()
    if not r:
        return None
    u = SimpleNamespace(**r._mapping)
    if u.ruolo == "entrambi":
        u.ruolo = session.get("ruolo", "cittadino")
    return u


@app.before_request
def proteggi():
    session.setdefault("csrf", secrets.token_hex(16))
    if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
        flash("La pagina era scaduta: riprova adesso.")
        return redirect(url_for("home", tipo=request.form.get("ruolo")))


@app.after_request
def niente_cache(risposta):
    if risposta.mimetype == "text/html":  # evita moduli vecchi col tasto Indietro
        risposta.headers["Cache-Control"] = "no-store"
    return risposta


def torna(p=""):
    return redirect(url_for("home", p=p))


@app.get("/")
def home():
    u = utente()
    pagina = request.args.get("p", "")
    righe, clienti, qr = [], [], {}
    scelta = request.args.get("id", type=int)
    if u:
        filtro = P.c.azienda == u.id if u.ruolo == "azienda" else P.c.cliente == u.email
        with db.connect() as c:
            righe = c.execute(select(P).where(filtro).order_by(P.c.id.desc())).all()
        valide = ["dashboard", "nuova", "registro", "clienti", "wallet", "conto", "partner", "profilo"] if u.ruolo == "azienda" else ["registro", "wallet", "conto", "partner", "budget", "profilo"]
        if pagina not in valide:
            pagina = valide[1] if u.ruolo == "azienda" else "registro"
        clienti = sorted({r.cliente for r in righe})
        for r in righe:
            if r.stato == "da pagare":
                link = url_for("apri", pid=r.id, c=secrets.token_hex(4), _external=True)
                qr[r.id] = segno.make(link, error="h").svg_data_uri(scale=8, border=1, light="#fff")
    info = {}
    if clienti:
        with db.connect() as c:
            info = {r.email: r for r in c.execute(select(U).where(U.c.email.in_(clienti))).all()}
    tipo = request.args.get("tipo")
    profilo = None
    if u:
        tipo = u.ruolo  # ogni account vede solo i propri dati
        with db.connect() as c:
            profilo = c.execute(select(PR).where(PR.c.utente == u.id, PR.c.tipo == tipo)).first()
    ultima = next((r for r in righe if r.id == scelta), righe[0] if righe else None)
    incassato = sum((r.digitale if r.stato != "da pagare" else 0) + (r.sepa if r.stato == "pagata" else 0) for r in righe)
    if not u:
        return render_template("login.html", scheda=request.args.get("scheda", "accedi"),
                               tipo=request.args.get("tipo", "cittadino"))
    return render_template("index.html", u=u, pagina=pagina, righe=righe, ultima=ultima, qr=qr,
                           clienti=clienti, info=info, profilo=profilo, tipo_dati=tipo, colori=COLORI, incassato=incassato,
                           attesa=sum(r.totale - r.sconto for r in righe) - incassato)


@app.get("/apri/<int:pid>")
def apri(pid):
    """Link contenuto nel QR."""
    return redirect(url_for("home", p="registro", id=pid))


MITTENTE = os.environ.get("SMTP_USER", "").strip()
CHIAVE_MAIL = "".join(os.environ.get("SMTP_PASSWORD", "").split())  # toglie ogni spazio
firma = URLSafeTimedSerializer(app.secret_key, salt="verifica-email")


def invia_mail(a, nome, link):
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = "Conferma il tuo accesso a EuroSync Pay", f"EuroSync Pay <{MITTENTE}>", a
    m.set_content(f"Ciao {nome}, conferma l'accesso entro 10 minuti: {link}\nSe non sei stato tu, ignora questa email.")
    m.add_alternative(f"""<div style="font-family:Arial,sans-serif;max-width:460px;margin:auto;text-align:center;padding:24px">
<img src="cid:logo" width="110" alt="EuroSync Pay"><h1 style="color:#12243d">EuroSync Pay</h1>
<p>Ciao {escape(nome)}, clicca il pulsante per verificare la tua email ed entrare.</p>
<p><a href="{escape(link)}" style="display:inline-block;background:#0d9468;color:#fff;padding:14px 28px;border-radius:10px;text-decoration:none;font-weight:bold">Verifica email</a></p>
<p style="color:#667;font-size:12px">Il link vale 10 minuti. Se non sei stato tu, ignora questa email.</p></div>""", subtype="html")
    logo = os.path.join(app.root_path, "templates", "logo.png")
    if os.path.exists(logo):  # senza logo l'email parte comunque
        with open(logo, "rb") as f:
            m.get_payload()[1].add_related(f.read(), "image", "png", cid="<logo>")
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=8) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(MITTENTE, CHIAVE_MAIL)
        smtp.send_message(m)


def apri_sessione(uid, ruolo, ricorda):
    session.clear()
    session["uid"], session["ruolo"] = uid, ruolo
    session.permanent = ricorda


def conferma(uid, email, nome, ruolo, ricorda=False):
    """Manda il link di verifica. Senza posta configurata fa entrare subito."""
    prima = urlsplit(request.referrer or "")
    pagina = "/?" + prima.query if prima.query and "scheda=" not in prima.query and "tipo=" not in prima.query else "/?p=dashboard"
    if not (MITTENTE and CHIAVE_MAIL):
        apri_sessione(uid, ruolo, ricorda)
        return redirect(pagina)
    token = firma.dumps([uid, ruolo, ricorda, pagina])
    try:
        invia_mail(email, nome, url_for("verifica", token=token, _external=True))
        flash(f"📩 Ti abbiamo scritto a {email}: clicca su “Verifica email” per entrare (guarda anche nello spam).")
    except (OSError, smtplib.SMTPException):
        app.logger.exception("Invio email fallito")
        flash("Non riesco a inviare l'email di conferma. Riprova tra poco.")
    return redirect(url_for("home", tipo=ruolo))


@app.get("/verifica/<token>")
def verifica(token):
    try:
        uid, ruolo, ricorda, pagina = firma.loads(token, max_age=int(timedelta(minutes=10).total_seconds()))
    except BadData:
        flash("Link scaduto o non valido: accedi di nuovo.")
        return torna()
    apri_sessione(uid, ruolo, ricorda)
    return redirect(pagina)


@app.post("/registrati")
def registrati():
    f = request.form
    email, pw, nome = f.get("email", "").strip().lower()[:120], f.get("password", ""), f.get("nome", "").strip()[:60]
    ruolo = "azienda" if f.get("ruolo") == "azienda" else "cittadino"
    piva = f.get("piva", "").strip()
    riprova = url_for("home", scheda="crea", tipo=ruolo)
    if ADMIN and email == ADMIN:
        flash("Indirizzo già registrato: usa Accedi.")
        return redirect(url_for("home", tipo=ruolo))
    if "@" not in email or len(pw) < 8 or not nome:
        flash("Compila tutto: la password deve avere almeno 8 caratteri.")
        return redirect(riprova)
    if ruolo == "azienda" and not (len(piva) == 11 and piva.isdigit()):
        flash("La Partita IVA deve avere 11 cifre.")
        return redirect(riprova)
    try:
        with db.begin() as c:
            uid = c.execute(insert(U).values(email=email, password=generate_password_hash(pw, method="pbkdf2"),
                                             ruolo=ruolo, nome=nome, wallet=0)).inserted_primary_key[0]
            if ruolo == "azienda":
                c.execute(insert(PI).values(utente=uid, numero=piva))
    except IntegrityError:
        flash("Indirizzo già registrato: usa Accedi.")
        return redirect(url_for("home", tipo=ruolo))
    return conferma(uid, email, nome, ruolo)


@app.post("/accedi")
def accedi():
    f = request.form
    with db.connect() as c:
        u = c.execute(select(U).where(U.c.email == f.get("email", "").strip().lower())).first()
    ruolo = "azienda" if f.get("ruolo") == "azienda" else "cittadino"
    if u and u.ruolo in (ruolo, "entrambi") and check_password_hash(u.password, f.get("password", "")):
        return conferma(u.id, u.email, u.nome, ruolo, bool(f.get("ricorda")))
    flash("Dati errati. Controlla email, password e tipo di account.")
    return redirect(url_for("home", tipo=f.get("ruolo")))


@app.post("/esci")
def esci():
    session.clear()
    return torna()


@app.post("/parcella")
def parcella():
    u, f = utente(), request.form
    tot = centesimi(f.get("importo", ""))
    cliente, descr = f.get("cliente", "").strip().lower()[:120], f.get("descrizione", "").strip()[:80]
    if not u or u.ruolo != "azienda" or not tot or "@" not in cliente or not descr:
        flash("Controlla email del cliente, descrizione e importo.")
        return torna("nuova")
    with db.begin() as c:
        c.execute(insert(P).values(azienda=u.id, cliente=cliente, descr=descr, totale=tot, sconto=0,
                                   digitale=min(tot, 300000), sepa=max(tot - 300000, 0), stato="da pagare"))
    flash("Parcella creata: il cliente può inquadrare il QR.")
    return torna("nuova")


def accredita(c, importo, *condizioni):
    for cond in condizioni:
        c.execute(update(U).where(cond).values(wallet=U.c.wallet + bonus(importo)))


@app.post("/paga/<int:pid>")
def paga(pid):
    u = utente()
    if not u or u.ruolo != "cittadino":
        abort(403)
    con_saldo = bool(request.form.get("usa_carta"))
    if not con_saldo and request.form.get("carta", "").replace(" ", "") != "4242424242424242":
        flash("Demo: usa solo la carta di prova 4242 4242 4242 4242. Mai una carta vera.")
        return torna("registro")
    with db.begin() as c:
        r = c.execute(select(P).where(P.c.id == pid, P.c.cliente == u.email)).first()
        if not r:
            abort(404)
        nel_wallet = c.execute(select(U.c.wallet).where(U.c.id == u.id)).scalar()
        sconto = min(nel_wallet, r.totale) if request.form.get("usa_wallet") else 0
        dovuto = r.totale - sconto
        dig, sepa = min(dovuto, 300000), max(dovuto - 300000, 0)
        blocca(c, u.id)
        if con_saldo and r.stato == "da pagare" and saldo(c, u.id, "carta") < dig:
            flash("Saldo della carta EuroSync insufficiente: ricaricala dal Conto Corrente.")
            return torna("registro")
        fatto = c.execute(update(P).where(P.c.id == pid, P.c.stato == "da pagare").values(
            sconto=sconto, digitale=dig, sepa=sepa, stato="attesa bonifico" if sepa else "pagata")).rowcount
        if fatto:
            preso = c.execute(update(U).where(U.c.id == u.id, U.c.wallet >= sconto).values(wallet=U.c.wallet - sconto)).rowcount
            if not preso:
                abort(409)
            accredita(c, dig, U.c.id == u.id, U.c.id == r.azienda)
            metodo = "Carta EuroSync" if con_saldo else "QR Code / Carta"
            muovi(c, r.azienda, "azienda", dig, f"Incasso Parcella n. {pid} (da {u.nome})"[:120], metodo)
            if con_saldo:
                muovi(c, u.id, "carta", -dig, f"Pagamento Parcella n. {pid}", metodo)
            muovi(c, u.id, "avviso", dig, f"Pagamento Parcella n. {pid} confermato", metodo)
            session["festa"] = True
            flash(f"Pagamento riuscito! Bonus: {euro(bonus(dig))}")
    return torna("registro")


@app.post("/bonifico/<int:pid>")
def bonifico(pid):
    u = utente()
    if not u or u.ruolo != "azienda":
        abort(403)
    with db.begin() as c:
        mia = (P.c.id == pid) & (P.c.azienda == u.id)
        r = c.execute(select(P).where(mia)).first()
        if r and c.execute(update(P).where(mia, P.c.stato == "attesa bonifico").values(stato="pagata")).rowcount:
            accredita(c, r.sepa, U.c.id == u.id, U.c.email == r.cliente)
            muovi(c, u.id, "azienda", r.sepa, f"Saldo Parcella n. {pid}", "Bonifico SEPA")
            chi = c.execute(select(U.c.id).where(U.c.email == r.cliente)).scalar()
            muovi(c, chi, "avviso", r.sepa, f"Bonifico Parcella n. {pid} confermato", "Bonifico SEPA")
            flash("Bonifico confermato.")
    return torna("registro")


@app.post("/profilo")
def salva_profilo():
    u, f = utente(), request.form
    if not u:
        abort(403)
    tipo = "azienda" if f.get("tipo") == "azienda" else "cittadino"
    nome = f.get("nome", "").strip()[:60]
    dati = {k: f.get(k, "").strip()[:n] for k, n in (("cf", 16), ("indirizzo", 120), ("telefono", 20), ("iban", 34))}
    dati["colore"] = f.get("colore") if f.get("colore") in COLORI else COLORI[0]
    mio = (PR.c.utente == u.id) & (PR.c.tipo == tipo)
    with db.begin() as c:
        if nome:
            c.execute(update(U).where(U.c.id == u.id).values(nome=nome))
        if not c.execute(update(PR).where(mio).values(**dati)).rowcount:
            c.execute(insert(PR).values(utente=u.id, tipo=tipo, **dati))
    flash("Modifiche salvate.")
    return redirect(url_for("home", p="profilo", tipo=tipo))


CATEGORIE = [("🏥 Salute & Visite Mediche", "medic visita psic dentist fisio salute clinic"),
             ("⚡ Utenze & Servizi", "luce gas acqua internet telefon bolletta utenz serviz"), ("🛒 Spese quotidiane", "")]


def riepilogo(u):
    ora = datetime.now(ZoneInfo("Europe/Rome"))
    totali = [0, 0, 0]
    with db.connect() as c:
        descr = {r.id: r.descr.lower() for r in c.execute(select(P).where(P.c.cliente == u.email)).all()}
        for m in c.execute(select(M).where(M.c.utente == u.id, M.c.conto == "avviso")).all():
            t = m.quando.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Rome"))
            numero = m.descr.split("n. ")[-1].split()[0]
            if (t.year, t.month) == (ora.year, ora.month) and numero.isdigit():
                d = descr.get(int(numero), "")
                totali[next((i for i in (0, 1) if any(k in d for k in CATEGORIE[i][1].split())), 2)] += m.importo
        limite = c.execute(select(BU.c.limite).where(BU.c.utente == u.id)).scalar() or 50000
    usato = sum(totali)
    return dict(usato=usato, limite=limite, percento=round(usato * 100 / limite),
                voci=[(n, v) for (n, _), v in zip(CATEGORIE, totali)])


# categorie per l'impresa: nome, filtro, sottotitolo, colore, icona (tracciato SVG)
AZIENDALI = [("Spedizione", "spedizione", "Logistica & Corrieri", "#f28c3a", "M12 3l8 4v10l-8 4-8-4V7zM4 7l8 4 8-4M12 11v10"),
             ("Cartoleria", "cartoleria", "Forniture & Cancelleria", "#3b97e3", "M5 3h10v18H5zM8 7h4M8 11h4M19 5v13l-1 3-1-3V5z"),
             ("Luce e Gas", "luce", "Utenze Energia", "#18a878", "M13 2L5 14h6l-1 8 9-13h-6z"),
             ("Materie prime", "materie", "Forniture & Materiali", "#eeb22b", "M12 3l9 5-9 5-9-5zM3 12l9 5 9-5M3 16l9 5 9-5"),
             ("Attrezzatura", "attrezzatura", "Strumenti & Macchinari", "#2298a6", "M14 7a4 4 0 015-4l-3 3 2 2 3-3a4 4 0 01-5 5l-8 9a2 2 0 01-3-3z"),
             ("Assicurazioni", "assicurazioni", "Polizze & Tutela Aziendale", "#5661c9", "M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6zM8 12l3 3 5-6")]


def nomi_partner(ruolo):
    return [p[0] for p in (AZIENDALI if ruolo == "azienda" else PARTNER)]


@app.context_processor
def aiuti_partner():
    def piva():
        with db.connect() as c:
            return c.execute(select(PI.c.numero).where(PI.c.utente == utente().id)).scalar()
    def dati_buoni():
        with db.connect() as c:
            righe = c.execute(select(B).where(B.c.utente == utente().id, B.c.stato == "attivo", B.c.partner.in_(nomi_partner(utente().ruolo))).order_by(B.c.id.desc())).all()
        return [(b, segno.make(f"EUROSYNC-DEMO|{b.codice}|{b.importo/100:.2f}", error="h").svg_data_uri(scale=6, border=1, light="#fff")) for b in righe]
    return dict(dati_buoni=dati_buoni, partner=PARTNER, aziendali=AZIENDALI, piva=piva)


@app.post("/buono")
def buono():
    u, f = utente(), request.form
    if not u:
        abort(403)
    v, nome = centesimi(f.get("importo", "")), f.get("partner")
    cifre = 6 if u.ruolo == "azienda" else 8
    if not v or nome not in nomi_partner(u.ruolo):
        flash("Importo non valido.")
        return torna("partner")
    for _ in range(5):  # riprova nel caso raro di codice già usato
        try:
            with db.begin() as c:
                if not c.execute(update(U).where(U.c.id == u.id, U.c.wallet >= v).values(wallet=U.c.wallet - v)).rowcount:
                    flash("Saldo del My Wallet insufficiente.")
                    return torna("partner")
                c.execute(insert(B).values(utente=u.id, partner=nome, importo=v, stato="attivo",
                                           codice=f"{secrets.randbelow(10**cifre):0{cifre}d}"))
            flash("💡 Buono creato con successo: mostra il codice o inquadra il QR code in cassa.")
            break
        except IntegrityError:
            continue
    return torna("partner")


@app.post("/buono/<int:bid>/annulla")
def annulla_buono(bid):
    u = utente()
    if not u:
        abort(403)
    with db.begin() as c:
        mio = (B.c.id == bid) & (B.c.utente == u.id) & (B.c.stato == "attivo")
        b = c.execute(select(B).where(mio)).first()
        if b and c.execute(update(B).where(mio).values(stato="annullato")).rowcount:
            c.execute(update(U).where(U.c.id == u.id).values(wallet=U.c.wallet + b.importo))
            flash("Buono annullato: l'importo è tornato nel My Wallet.")
    return torna("partner")


@app.context_processor
def aiuti_budget():
    def dati_budget():
        u = utente()
        d = riepilogo(u)
        with db.connect() as c:
            d["mie"] = c.execute(select(D).where(D.c.da == u.id).order_by(D.c.id.desc())).all()
            d["ricevute"] = c.execute(select(D, U.c.nome).join(U, U.c.id == D.c.da).where(D.c.a == u.email, D.c.stato == "attesa")).all()
        d["contatti"] = list(dict.fromkeys(x.a for x in d["mie"]))[:3]
        return d
    return dict(dati_budget=dati_budget)


def cittadino():
    u = utente()
    if not u or u.ruolo != "cittadino":
        abort(403)
    return u


@app.post("/colore")
def colore():
    u, scelto = utente(), request.form.get("colore")
    if not u or scelto not in COLORI:
        abort(400)
    mio = (PR.c.utente == u.id) & (PR.c.tipo == u.ruolo)
    with db.begin() as c:
        if not c.execute(update(PR).where(mio).values(colore=scelto)).rowcount:
            c.execute(insert(PR).values(utente=u.id, tipo=u.ruolo, colore=scelto, cf="", indirizzo="", telefono="", iban=""))
    return "", 204


@app.post("/budget")
def limite():
    u = cittadino()
    v = min(max(request.form.get("limite", 500, type=int), 100), 2000) * 100
    with db.begin() as c:
        if not c.execute(update(BU).where(BU.c.utente == u.id).values(limite=v)).rowcount:
            c.execute(insert(BU).values(utente=u.id, limite=v))
    return torna("budget")


@app.post("/dividi")
def dividi():
    u, f = cittadino(), request.form
    chi = list(dict.fromkeys(x.strip().lower() for x in f.get("contatti", "").split(",") if x.strip()))[:8]
    with db.begin() as c:
        blocca(c, u.id)
        r = c.execute(select(P).where(P.c.id == f.get("parcella", type=int), P.c.cliente == u.email, P.c.stato == "pagata")).first()
        if not r or not chi or any("@" not in x or len(x) > 120 or x == u.email for x in chi):
            flash("Scegli una parcella pagata e scrivi le email dei contatti (non la tua).")
            return torna("budget")
        pagato = r.totale - r.sconto
        modo = f.get("modo")
        if modo == "personali":
            quote = [centesimi(x) for x in f.get("importi", "").split(";") if x.strip()]
        elif modo == "uguali":
            quote = [pagato // (len(chi) + 1)] * len(chi)
        else:
            quote = [pagato // 2] if len(chi) == 1 else []
        gia = c.execute(select(func.coalesce(func.sum(D.c.importo), 0)).where(
            D.c.da == u.id, D.c.parcella == r.id, D.c.stato != "rifiutata")).scalar()
        if len(quote) != len(chi) or not all(quote) or gia + sum(quote) > pagato:
            flash("Quote non valide: a metà serve un solo contatto, e non puoi chiedere più di quanto hai pagato.")
            return torna("budget")
        for email, q in zip(chi, quote):
            c.execute(insert(D).values(da=u.id, a=email, parcella=r.id, importo=q, stato="attesa"))
    flash("Richiesta di divisione inviata.")
    return torna("budget")


@app.post("/rimborso/<int:rid>")
def rimborso(rid):
    u = cittadino()
    accetta = request.form.get("scelta") == "accetta"
    with db.begin() as c:
        blocca(c, u.id)
        d = c.execute(select(D).where(D.c.id == rid, D.c.a == u.email, D.c.stato == "attesa")).first()
        if not d:
            abort(404)
        if accetta and saldo(c, u.id, "cittadino") < d.importo:
            flash("Saldo del conto insufficiente: ricaricalo dal Conto Corrente.")
            return torna("budget")
        c.execute(update(D).where(D.c.id == rid).values(stato="accettata" if accetta else "rifiutata"))
        if accetta:
            muovi(c, u.id, "cittadino", -d.importo, f"Rimborso inviato (parcella n. {d.parcella})", "Split Pay")
            muovi(c, d.da, "cittadino", d.importo, f"Rimborso ricevuto da {u.nome}"[:120], "Split Pay")
    flash("Rimborso pagato." if accetta else "Richiesta rifiutata.")
    return torna("budget")


@app.context_processor
def aiuti():
    def dati_conto():
        u = utente()
        with db.connect() as c:
            mov = c.execute(select(M).where(M.c.utente == u.id, M.c.conto == u.ruolo).order_by(M.c.id.desc())).all()
            d = dict(saldo=saldo(c, u.id, u.ruolo), carta=saldo(c, u.id, "carta"))
        d["mov"] = [(m, m.quando.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Rome"))) for m in mov]
        return d
    def pagamenti():
        """numero parcella -> (data del pagamento, metodo)"""
        u, esito = utente(), {}
        with db.connect() as c:
            for m in c.execute(select(M).where(M.c.utente == u.id, M.c.conto == "avviso").order_by(M.c.id)).all():
                numero = m.descr.split("n. ")[-1].split()[0]
                if m.descr.startswith("Pagamento") and numero.isdigit():
                    data = m.quando.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Rome"))
                    mese = "Gen Feb Mar Apr Mag Giu Lug Ago Set Ott Nov Dic".split()[data.month - 1]
                    esito[int(numero)] = (f"{data.day} {mese} {data.year}", m.metodo)
        return esito
    return dict(dati_conto=dati_conto, pagamenti=pagamenti)


def crea_pdf(righe):
    testo = "BT /F1 12 Tf 60 780 Td 22 TL " + " ".join(
        "(%s) Tj T*" % r.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for r in righe) + " ET"
    flusso = testo.encode("cp1252", "replace")
    oggetti = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>",
               b"<</Length %d>>stream\n%s\nendstream" % (len(flusso), flusso)]
    pdf, posizioni = b"%PDF-1.4\n", []
    for i, o in enumerate(oggetti, 1):
        posizioni.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (i, o)
    inizio = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % p for p in posizioni)
    return pdf + b"trailer\n<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % inizio


@app.get("/ricevuta/<int:pid>")
def ricevuta(pid):
    u = utente()
    if not u or u.ruolo != "cittadino":
        abort(403)
    with db.connect() as c:
        r = c.execute(select(P).where(P.c.id == pid, P.c.cliente == u.email, P.c.stato != "da pagare")).first()
    if not r:
        abort(404)
    pdf = crea_pdf(["EuroSync Pay - Ricevuta dimostrativa (nessun valore fiscale)", "",
                    f"Parcella n. {r.id}: {r.descr}", f"Cliente: {u.nome} - {u.email}",
                    f"Totale: {euro(r.totale)}", f"Dal wallet: {euro(r.sconto)}",
                    f"Euro digitale: {euro(r.digitale)}", f"Bonifico SEPA: {euro(r.sepa)}", f"Stato: {r.stato}"])
    return app.response_class(pdf, mimetype="application/pdf",
                              headers={"Content-Disposition": f"attachment; filename=ricevuta-{r.id}.pdf"})


@app.post("/conto/<azione>")
def conto(azione):
    u, v = utente(), centesimi(request.form.get("importo", ""))
    ok = False
    if u and v:
        with db.begin() as c:
            blocca(c, u.id)
            if azione == "ricarica" and u.ruolo == "cittadino":
                muovi(c, u.id, "cittadino", v, "Ricarica conto online", "Simulata")
                ok = True
            elif saldo(c, u.id, u.ruolo) >= v:
                if azione == "carta" and u.ruolo == "cittadino":
                    muovi(c, u.id, "cittadino", -v, "Ricarica carta EuroSync", "Trasferimento")
                    muovi(c, u.id, "carta", v, "Ricarica dal conto", "Trasferimento")
                    ok = True
                elif azione == "bonifico" and u.ruolo == "azienda":
                    muovi(c, u.id, "azienda", -v, "Bonifico al conto aziendale", "Bonifico SEPA (simulato)")
                    ok = True
    flash("Operazione completata." if ok else "Importo non valido o saldo insufficiente.")
    return torna("conto")


@app.get("/notifiche")
def notifiche():
    u = utente()
    if not u:
        abort(403)
    conto = "azienda" if u.ruolo == "azienda" else "avviso"
    with db.connect() as c:
        visto = c.execute(select(V.c.ultimo).where(V.c.utente == u.id, V.c.ruolo == u.ruolo)).scalar() or 0
        mov = c.execute(select(M).where(M.c.utente == u.id, M.c.conto == conto, M.c.importo > 0).order_by(M.c.id.desc()).limit(8)).all()
        da_pagare = [] if u.ruolo == "azienda" else c.execute(select(P).where(P.c.cliente == u.email, P.c.stato == "da pagare")).all()
    voci = [{"t": f"Da pagare: {r.descr} ({euro(r.totale)})", "h": f"/?p=registro&id={r.id}"} for r in da_pagare]
    voci += [{"t": f"✓ {m.descr}: {euro(m.importo)}", "h": "/?p=conto" if u.ruolo == "azienda" else "/?p=registro"} for m in mov]
    extra = []
    if u.ruolo == "cittadino":
        with db.connect() as c:
            for d in c.execute(select(D).where(D.c.a == u.email, D.c.stato == "attesa")).all():
                extra.append({"t": f"Richiesta di rimborso: {euro(d.importo)}", "h": "/?p=budget"})
        b = riepilogo(u)
        if b["percento"] >= 80:
            extra.append({"t": f"Hai usato il {b['percento']}% del budget mensile", "h": "/?p=budget"})
    voci = extra + voci
    return {"n": len(extra) + len(da_pagare) + sum(m.id > visto for m in mov), "voci": voci, "ultimo": mov[0].id if mov else 0}


@app.post("/visto")
def visto():
    u, n = utente(), request.form.get("ultimo", type=int)
    if u and n:
        mio = (V.c.utente == u.id) & (V.c.ruolo == u.ruolo)
        with db.begin() as c:
            blocca(c, u.id)
            if not c.execute(update(V).where(mio).values(ultimo=n)).rowcount:
                c.execute(insert(V).values(utente=u.id, ruolo=u.ruolo, ultimo=n))
    return "", 204


@app.post("/reinvesti")
def reinvesti():
    u, v = utente(), centesimi(request.form.get("importo", ""))
    ok = 0
    if u and v:
        with db.begin() as c:
            ok = c.execute(update(U).where(U.c.id == u.id, U.c.wallet >= v).values(wallet=U.c.wallet - v)).rowcount
    flash(f"Hai reinvestito {euro(v)}." if ok else "Importo non valido o saldo insufficiente.")
    return torna("wallet")


if __name__ == "__main__":
    app.run(debug=True)
