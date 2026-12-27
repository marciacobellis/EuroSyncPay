"""EuroSync Pay: progetto didattico. Account reali, denaro simulato."""
import os, secrets, smtplib, ssl
from datetime import timedelta
from email.message import EmailMessage
from html import escape
from urllib.parse import urlsplit
from itsdangerous import URLSafeTimedSerializer, BadData
from types import SimpleNamespace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from flask import Flask, render_template, request, session, redirect, url_for, flash, abort
from sqlalchemy import create_engine, MetaData, Table, Column, Integer, String, select, insert, update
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
meta.create_all(db)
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
        valide = ["dashboard", "nuova", "registro", "clienti", "wallet", "profilo"] if u.ruolo == "azienda" else ["registro", "wallet", "profilo"]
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
        tipo = tipo if tipo in ("cittadino", "azienda") else u.ruolo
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
    if request.form.get("carta", "").replace(" ", "") != "4242424242424242":
        flash("Demo: usa solo la carta di prova 4242 4242 4242 4242. Mai una carta vera.")
        return torna("registro")
    with db.begin() as c:
        r = c.execute(select(P).where(P.c.id == pid, P.c.cliente == u.email)).first()
        if not r:
            abort(404)
        saldo = c.execute(select(U.c.wallet).where(U.c.id == u.id)).scalar()
        sconto = min(saldo, r.totale) if request.form.get("usa_wallet") else 0
        dovuto = r.totale - sconto
        dig, sepa = min(dovuto, 300000), max(dovuto - 300000, 0)
        fatto = c.execute(update(P).where(P.c.id == pid, P.c.stato == "da pagare").values(
            sconto=sconto, digitale=dig, sepa=sepa, stato="attesa bonifico" if sepa else "pagata")).rowcount
        if fatto:
            preso = c.execute(update(U).where(U.c.id == u.id, U.c.wallet >= sconto).values(wallet=U.c.wallet - sconto)).rowcount
            if not preso:
                abort(409)
            accredita(c, dig, U.c.id == u.id, U.c.id == r.azienda)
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
