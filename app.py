import os
import sqlite3
import secrets
import hashlib
import hmac
import io
import re
import unicodedata
from pydantic import BaseModel, Field
from datetime import date, datetime, timedelta
from contextlib import contextmanager
from fastapi import FastAPI, Request, Form, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, PageBreak
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet

DB = os.getenv("MV_DB", "mv_entregas.db")
PASSWORD = os.getenv("MV_PASSWORD")
if not PASSWORD:
    raise RuntimeError("Configure MV_PASSWORD no ambiente antes de iniciar.")
SECRET = os.getenv("MV_SESSION_SECRET") or secrets.token_hex(32)
app = FastAPI(title="MV Entregas")
app.add_middleware(SessionMiddleware, secret_key=SECRET, same_site="lax", https_only=os.getenv("MV_HTTPS") == "1")
templates = Jinja2Templates(directory="templates")

@contextmanager
def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS drivers (
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, plate TEXT NOT NULL,
      cpf TEXT NOT NULL UNIQUE, rate_cents INTEGER NOT NULL CHECK(rate_cents>=0)
    );
    CREATE TABLE IF NOT EXISTS driver_photos (driver_id INTEGER PRIMARY KEY REFERENCES drivers(id) ON DELETE CASCADE, photo BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS deliveries (
      id INTEGER PRIMARY KEY, driver_id INTEGER NOT NULL REFERENCES drivers(id),
      day TEXT NOT NULL, packages INTEGER NOT NULL CHECK(packages>=0),
      rate_cents INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS ml_driver_links (
      source_name TEXT PRIMARY KEY,
      driver_id INTEGER NOT NULL REFERENCES drivers(id)
    );
    CREATE TABLE IF NOT EXISTS ml_progress (
      driver_id INTEGER NOT NULL REFERENCES drivers(id),
      day TEXT NOT NULL,
      processed INTEGER NOT NULL CHECK(processed>=0),
      total INTEGER NOT NULL CHECK(total>=0),
      failures INTEGER NOT NULL CHECK(failures>=0),
      packages INTEGER NOT NULL CHECK(packages>=0),
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(driver_id,day)
    );
    CREATE TABLE IF NOT EXISTS audit (
      id INTEGER PRIMARY KEY, action TEXT NOT NULL, delivery_id INTEGER,
      details TEXT, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    """)
    columns={r["name"] for r in c.execute("PRAGMA table_info(ml_progress)")}
    if "status" not in columns:
        c.execute("ALTER TABLE ml_progress ADD COLUMN status TEXT NOT NULL DEFAULT 'em_progresso'")
    if "finalized_at" not in columns:
        c.execute("ALTER TABLE ml_progress ADD COLUMN finalized_at TEXT")
    if "source" not in {r["name"] for r in c.execute("PRAGMA table_info(deliveries)")}:
        c.execute("ALTER TABLE deliveries ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS route_daily_unique ON deliveries(driver_id,day) WHERE source='route_file'")
    c.execute("DROP VIEW IF EXISTS combined_deliveries")
    c.execute("""CREATE VIEW combined_deliveries AS
      SELECT driver_id,day,packages,rate_cents FROM deliveries
      UNION ALL
      SELECT m.driver_id,m.day,m.packages,d.rate_cents
      FROM ml_progress m JOIN drivers d ON d.id=m.driver_id
      WHERE NOT EXISTS (SELECT 1 FROM deliveries e WHERE e.driver_id=m.driver_id AND e.day=m.day AND e.source='route_file')""")

class MLDriver(BaseModel):
    nome: str = Field(min_length=3, max_length=160)
    processados: int = Field(ge=0, le=100000)
    total: int = Field(ge=0, le=100000)
    falhas: int = Field(ge=0, le=100000)
    status: str = Field(pattern="^(em_progresso|finalizado)$")

class MLBatch(BaseModel):
    motoristas: list[MLDriver] = Field(min_length=1,max_length=200)
    dia: date

def normalize_name(name):
    return " ".join(unicodedata.normalize("NFKD",name).casefold().split())

@app.post("/api/ml/sync")
def sync_ml(request:Request, payload:MLBatch):
    # O endpoint aceita somente chamadas originadas no proprio computador.
    if request.client is None or request.client.host not in ("127.0.0.1","::1"):
        raise HTTPException(403,"Somente acesso local")
    expected=os.getenv("MV_SYNC_TOKEN","")
    received=request.headers.get("X-MV-Sync-Token","")
    if len(expected)<24 or not hmac.compare_digest(expected,received):
        raise HTTPException(401,"Token de sincronizacao invalido")
    if payload.dia > date.today() or payload.dia < date.today()-timedelta(days=1):
        raise HTTPException(400,"Data da rota fora da janela permitida")
    day=str(payload.dia)
    updated=created=0
    with db() as c:
        existing=c.execute("SELECT id,name FROM drivers").fetchall()
        links={r["source_name"]:r["driver_id"] for r in c.execute("SELECT source_name,driver_id FROM ml_driver_links")}
        known={}
        for d in existing:
            known.setdefault(normalize_name(d["name"]),[]).append(d["id"])
        seen=set()
        for item in payload.motoristas:
            name=" ".join(item.nome.split())
            key=normalize_name(name)
            if key in seen or not key or item.processados>item.total or item.falhas>item.processados:
                raise HTTPException(400,"Dados de motorista inconsistentes")
            seen.add(key)
            matches=[links[key]] if key in links else known.get(key,[])
            if len(matches)>1:
                raise HTTPException(409,"Nome duplicado no cadastro: "+name)
            if matches:
                driver_id=matches[0]
            else:
                # Identificador interno provisório; nao e um CPF real.
                import uuid
                marker="ML-PENDENTE-"+uuid.uuid4().hex
                cur=c.execute("INSERT INTO drivers(name,plate,cpf,rate_cents) VALUES(?,?,?,0)",
                              (name,"PENDENTE",marker))
                driver_id=cur.lastrowid
                known[key]=[driver_id]
                created+=1
            c.execute("INSERT OR IGNORE INTO ml_driver_links(source_name,driver_id) VALUES(?,?)",(key,driver_id))
            packages=item.processados-item.falhas
            prior=c.execute("SELECT processed,total,failures,status FROM ml_progress WHERE driver_id=? AND day=?",(driver_id,day)).fetchone()
            # Uma rota finalizada nunca volta a 'em progresso' nem perde pacotes.
            if prior and prior["status"]=="finalizado" and item.status!="finalizado":
                continue
            if prior and item.processados < prior["processed"]:
                continue
            c.execute("""INSERT INTO ml_progress(driver_id,day,processed,total,failures,packages,status,finalized_at,updated_at)
                         VALUES(?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                         ON CONFLICT(driver_id,day) DO UPDATE SET
                         processed=excluded.processed,total=excluded.total,
                         failures=excluded.failures,packages=excluded.packages,
                         status=excluded.status,
                         finalized_at=CASE WHEN ml_progress.finalized_at IS NOT NULL
                           THEN ml_progress.finalized_at ELSE excluded.finalized_at END,
                         updated_at=CURRENT_TIMESTAMP""",
                      (driver_id,day,item.processados,item.total,item.falhas,packages,item.status,
                       datetime.now().isoformat(timespec="seconds") if item.status=="finalizado" else None))
            updated+=1
    return {"ok":True,"data":day,"motoristas":updated,"novos":created}

def auth(request):
    if not request.session.get("auth"):
        raise HTTPException(401, "Acesso não autorizado")

def csrf(request, token):
    if not token or not hmac.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(403, "Token de segurança inválido")

def render(request, page, **ctx):
    request.session.setdefault("csrf", secrets.token_urlsafe(32))
    return templates.TemplateResponse(request, "index.html", {"page": page, "csrf": request.session["csrf"], **ctx})

def cents(value):
    from decimal import Decimal, InvalidOperation
    try:
        v = Decimal(value.replace(",", "."))
        n = int((v * 100).quantize(Decimal("1")))
        if n < 0: raise ValueError()
        return n
    except (InvalidOperation, ValueError):
        raise HTTPException(400, "Valor inválido")

def period_bounds(today, period):
    if period == "dia":
        return today, today
    if period == "semana":
        return today - timedelta(days=today.weekday()), today
    if period == "mes":
        return today.replace(day=1), today
    return today.replace(day=1 if today.day <= 15 else 16), today


@app.get("/", response_class=HTMLResponse)
def home(request: Request, periodo: str = "quinzena"):
    if not request.session.get("auth"):
        return render(request, "login")
    if periodo not in ("dia", "semana", "quinzena", "mes"):
        periodo = "quinzena"
    today = date.today()
    start, end = period_bounds(today, periodo)
    with db() as c:
        operational_days = {}
        for rec in c.execute("SELECT day,payload FROM route_imports WHERE stage=2 AND day BETWEEN ? AND ?",(str(min(start,today-timedelta(days=6))),str(end))).fetchall():
            units={}
            for p in apply_route_status(c,rec["day"],json.loads(rec["payload"])):
                for sid,status in zip(p.get("ids") or [],p.get("statuses") or []):
                    if sid: units.setdefault(str(sid),set()).add(status)
            operational_days[rec["day"]]=dict(total=len(units),delivered=sum(v=={"delivered"} for v in units.values()),failed=sum(v=={"failed"} for v in units.values()),pending=sum(v=={"pending"} for v in units.values()))
        operational={k:sum(v[k] for day,v in operational_days.items() if str(start)<=day<=str(end)) for k in ("total","delivered","failed","pending")}
        operational.update(expected=0,missing=0,review=0,expected_days=0)
        for rec in c.execute("SELECT day,payload FROM route_imports WHERE stage=1 AND day BETWEEN ? AND ?",(str(start),str(end))).fetchall():
            first=json.loads(rec["payload"])
            second=route_rows(c,rec["day"])
            agency_reconciliation(c,rec["day"],first,second)
            operational["expected"]+=sum(p["quantidade"] for p in first)
            operational["expected_days"]+=1
            if rec["day"] in operational_days:
                operational["missing"]+=max(0,sum(p["quantidade"] for p in first)-operational_days[rec["day"]]["total"])
        operational["days"]=sum(str(start)<=day<=str(end) for day in operational_days)
        operational["rate"]=round(100*operational["delivered"]/operational["total"],2) if operational["total"] else None
        performance=[]
        for offset in range(6,-1,-1):
            day=today-timedelta(days=offset)
            v=operational_days.get(str(day))
            performance.append(dict(label=day.strftime("%d/%m"),rate=round(100*v["delivered"]/v["total"],2) if v and v["total"] else None))
        stats = {}
        for key in ("dia", "semana", "quinzena", "mes"):
            first, last = period_bounds(today, key)
            r = c.execute(
                "SELECT COALESCE(SUM(packages),0) n, COALESCE(SUM(packages*rate_cents),0) v "
                "FROM combined_deliveries WHERE day BETWEEN ? AND ?", (str(first), str(last))
            ).fetchone()
            stats[key] = dict(r)
        ranking = [dict(row) for row in c.execute(
            "SELECT d.id,d.name, EXISTS(SELECT 1 FROM driver_photos p WHERE p.driver_id=d.id) has_photo, COALESCE(SUM(e.packages),0) n, "
            "COALESCE(SUM(e.packages*e.rate_cents),0) v "
            "FROM drivers d LEFT JOIN combined_deliveries e ON e.driver_id=d.id "
            "AND e.day BETWEEN ? AND ? GROUP BY d.id ORDER BY n DESC,d.name",
            (str(start), str(end))
        ).fetchall()]
        daily = {row["day"]: dict(row) for row in c.execute(
            "SELECT day,SUM(packages) n,SUM(packages*rate_cents) v "
            "FROM combined_deliveries WHERE day BETWEEN ? AND ? GROUP BY day ORDER BY day",
            (str(start), str(end))
        ).fetchall()}
        daily_drivers = {}
        for row in c.execute(
            "SELECT e.day,d.name,SUM(e.packages) n,SUM(e.packages*e.rate_cents) v "
            "FROM combined_deliveries e JOIN drivers d ON d.id=e.driver_id "
            "WHERE e.day BETWEEN ? AND ? GROUP BY e.day,d.id ORDER BY e.day,n DESC,d.name",
            (str(start),str(end))
        ):
            daily_drivers.setdefault(row["day"],[]).append(dict(row))
        active_drivers = c.execute(
            "SELECT COUNT(DISTINCT driver_id) n FROM combined_deliveries WHERE day BETWEEN ? AND ?",
            (str(start), str(end))
        ).fetchone()["n"]
    days = []
    current = start
    while current <= end:
        record = daily.get(str(current), {"n": 0, "v": 0})
        days.append({"label": current.strftime("%d/%m"), "n": record["n"], "v": record["v"], "drivers": daily_drivers.get(str(current), [])})
        current += timedelta(days=1)
    selected = stats[periodo]
    max_daily = max((row["n"] for row in days), default=0)
    max_driver = max((row["n"] for row in ranking), default=0)
    return render(
        request, "dashboard", stats=stats, ranking=ranking, days=days,
        periodo=periodo, selected=selected, active_drivers=active_drivers, operational=operational, performance=performance,
        max_daily=max_daily, max_driver=max_driver,
        period_label=f"{start.strftime('%d/%m/%Y')} a {end.strftime('%d/%m/%Y')}"
    )


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    if not hmac.compare_digest(password.encode(), PASSWORD.encode()):
        return render(request, "login", error="Senha incorreta")
    request.session.clear()
    request.session["auth"] = True
    request.session["csrf"] = secrets.token_urlsafe(32)
    return RedirectResponse("/",303)

@app.post("/logout")
def logout(request: Request, token: str = Form(...)):
    auth(request); csrf(request,token)
    request.session.clear()
    return RedirectResponse("/",303)

@app.get("/motoristas", response_class=HTMLResponse)
def drivers(request: Request):
    auth(request)
    with db() as c:
        ds=c.execute("SELECT d.*, EXISTS(SELECT 1 FROM driver_photos p WHERE p.driver_id=d.id) has_photo FROM drivers d ORDER BY name").fetchall()
        entries=c.execute("SELECT e.*,d.name FROM deliveries e JOIN drivers d ON d.id=e.driver_id ORDER BY e.day DESC,e.id DESC LIMIT 100").fetchall()
    return render(request,"motoristas",drivers=ds,entries=entries)

@app.post("/motoristas")
def add_driver(request: Request, token: str=Form(...), name: str=Form(...), plate: str=Form(...), cpf: str=Form(...), rate: str=Form(...)):
    auth(request); csrf(request,token)
    digits="".join(ch for ch in cpf if ch.isdigit())
    if len(digits)!=11 or not name.strip() or not plate.strip(): raise HTTPException(400,"Dados inválidos")
    with db() as c:
        try:
            matches=[d for d in c.execute("SELECT id,name,cpf FROM drivers") if normalize_name(d["name"])==normalize_name(name)]
            if len(matches)==1 and matches[0]["cpf"].startswith("ML-PENDENTE-"):
                did=matches[0]["id"]
                c.execute("UPDATE drivers SET name=?,plate=?,cpf=?,rate_cents=? WHERE id=?",(name.strip(),plate.strip().upper(),digits,cents(rate),did))
            elif matches:
                raise HTTPException(409,"Motorista já cadastrado; utilize editar")
            else:
                did=c.execute("INSERT INTO drivers(name,plate,cpf,rate_cents) VALUES(?,?,?,?)",(name.strip(),plate.strip().upper(),digits,cents(rate))).lastrowid
            recover_driver_routes(c,did)
        except sqlite3.IntegrityError: raise HTTPException(400,"CPF já cadastrado")
    return RedirectResponse("/motoristas",303)

@app.post("/motoristas/{driver_id}/editar")
def edit_driver(request: Request, driver_id:int, token:str=Form(...), name:str=Form(...),plate:str=Form(...),cpf:str=Form(...),rate:str=Form(...)):
    auth(request);csrf(request,token)
    with db() as c:
        old=c.execute("SELECT cpf,plate FROM drivers WHERE id=?",(driver_id,)).fetchone()
        if not old:raise HTTPException(404,"Motorista não encontrado")
        provisional=old["cpf"].startswith("ML-PENDENTE-")
        digits="".join(ch for ch in cpf if ch.isdigit())
        # Permite manter o identificador provisório; nunca interpreta como CPF.
        if provisional and (cpf==old["cpf"] or not cpf.strip()):
            stored_cpf=old["cpf"]
        elif len(digits)==11:
            stored_cpf=digits
        else:
            raise HTTPException(400,"Informe CPF válido ou mantenha o cadastro provisório")
        plate_value=plate.strip().upper()
        if not name.strip() or not plate_value:
            raise HTTPException(400,"Nome e placa são obrigatórios")
        try:
            c.execute("UPDATE drivers SET name=?,plate=?,cpf=?,rate_cents=? WHERE id=?",
                      (name.strip(),plate_value,stored_cpf,cents(rate),driver_id))
            recover_driver_routes(c,driver_id)
        except sqlite3.IntegrityError:
            raise HTTPException(400,"CPF já cadastrado")
    return RedirectResponse("/motoristas",303)


@app.get("/motoristas/{driver_id}/foto")
def driver_photo(request: Request, driver_id: int):
    auth(request)
    with db() as c:
        row=c.execute("SELECT photo FROM driver_photos WHERE driver_id=?",(driver_id,)).fetchone()
    if not row: raise HTTPException(404,"Foto não cadastrada")
    return Response(row["photo"],media_type="image/jpeg",headers={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"})

@app.post("/motoristas/{driver_id}/foto")
def save_driver_photo(request: Request, driver_id: int, token: str=Form(...), foto: UploadFile|None=File(None), remover: str=Form("")):
    auth(request); csrf(request,token)
    with db() as c:
        if not c.execute("SELECT 1 FROM drivers WHERE id=?",(driver_id,)).fetchone():
            raise HTTPException(404,"Motorista não encontrado")
        if remover=="1":
            c.execute("DELETE FROM driver_photos WHERE driver_id=?",(driver_id,))
        else:
            if not foto: raise HTTPException(400,"Selecione uma foto")
            raw=foto.file.read(5*1024*1024+1)
            if len(raw)>5*1024*1024: raise HTTPException(400,"Foto deve ter até 5 MB")
            from PIL import Image, ImageOps
            try:
                with Image.open(io.BytesIO(raw)) as im:
                    if im.format not in ("JPEG","PNG","WEBP") or im.width*im.height>20000000:
                        raise ValueError("Formato ou tamanho inválido")
                    im=ImageOps.exif_transpose(im).convert("RGB")
                    im=ImageOps.fit(im,(320,320))
                    out=io.BytesIO()
                    im.save(out,format="JPEG",quality=88)
            except Exception:
                raise HTTPException(400,"Foto inválida. Use JPG, PNG ou WebP.")
            c.execute("INSERT INTO driver_photos(driver_id,photo) VALUES(?,?) ON CONFLICT(driver_id) DO UPDATE SET photo=excluded.photo",(driver_id,out.getvalue()))
    return RedirectResponse("/motoristas",303)

@app.post("/entregas")
def add_delivery(request: Request,token:str=Form(...),driver_id:int=Form(...),day:date=Form(...),packages:int=Form(...)):
    auth(request);csrf(request,token)
    if packages<0:raise HTTPException(400,"Quantidade inválida")
    with db() as c:
        d=c.execute("SELECT rate_cents FROM drivers WHERE id=?",(driver_id,)).fetchone()
        if not d:raise HTTPException(404,"Motorista não encontrado")
        c.execute("INSERT INTO deliveries(driver_id,day,packages,rate_cents) VALUES(?,?,?,?)",(driver_id,str(day),packages,d["rate_cents"]))
    return RedirectResponse("/motoristas",303)

@app.post("/entregas/{entry_id}/editar")
def edit_delivery(request:Request,entry_id:int,token:str=Form(...),driver_id:int=Form(...),day:date=Form(...),packages:int=Form(...)):
    auth(request);csrf(request,token)
    if packages<0:raise HTTPException(400,"Quantidade inválida")
    with db() as c:
        old=c.execute("SELECT * FROM deliveries WHERE id=?",(entry_id,)).fetchone()
        driver=c.execute("SELECT rate_cents FROM drivers WHERE id=?",(driver_id,)).fetchone()
        if not old or not driver:raise HTTPException(404,"Registro não encontrado")
        rate=old["rate_cents"] if old["driver_id"]==driver_id else driver["rate_cents"]
        c.execute("UPDATE deliveries SET driver_id=?,day=?,packages=?,rate_cents=? WHERE id=?",(driver_id,str(day),packages,rate,entry_id))
        c.execute("INSERT INTO audit(action,delivery_id,details) VALUES(?,?,?)",("editar",entry_id,str(dict(old))))
    return RedirectResponse("/motoristas",303)

@app.post("/entregas/{entry_id}/excluir")
def delete_delivery(request:Request,entry_id:int,token:str=Form(...)):
    auth(request);csrf(request,token)
    with db() as c:
        old=c.execute("SELECT * FROM deliveries WHERE id=?",(entry_id,)).fetchone()
        if old:
            c.execute("INSERT INTO audit(action,delivery_id,details) VALUES(?,?,?)",("excluir",entry_id,str(dict(old))))
            c.execute("DELETE FROM deliveries WHERE id=?",(entry_id,))
    return RedirectResponse("/motoristas",303)

def report_data(start,end,ids):
    if end<start:raise HTTPException(400,"Período inválido")
    with db() as c:
        drivers=c.execute("SELECT id,name FROM drivers ORDER BY name").fetchall()
        selected=[d for d in drivers if not ids or d["id"] in ids]
        links={r["source_name"]:r["driver_id"] for r in c.execute("SELECT source_name,driver_id FROM ml_driver_links")}
        names={}
        for d in drivers:
            names.setdefault(normalize_name(d["name"]),[]).append(d["id"])
        stats={}
        for rec in c.execute("SELECT day,payload FROM route_imports WHERE stage=2 AND day BETWEEN ? AND ?",(start,end)):
            for p in json.loads(rec["payload"]):
                key=normalize_name(str(p.get("motorista") or ""))
                matches=names.get(key,[])
                did=links.get(key, matches[0] if len(matches)==1 else None)
                if did is None: continue
                units=stats.setdefault((did,rec["day"]),{})
                for sid,status in zip(p.get("ids") or [],p.get("statuses") or []):
                    units.setdefault(str(sid),set()).add(status)
        result=[]
        for d in selected:
            rows={r["day"]:dict(r) for r in c.execute("""SELECT day,SUM(packages) n,SUM(packages*rate_cents) v
FROM combined_deliveries WHERE driver_id=? AND day BETWEEN ? AND ? GROUP BY day""",(d["id"],start,end))}
            progress={r["day"]:dict(r) for r in c.execute("SELECT * FROM ml_progress WHERE driver_id=? AND day BETWEEN ? AND ?",(d["id"],start,end))}
            days=set(rows)|set(progress)|{day for did,day in stats if did==d["id"]}
            for day in sorted(days):
                r=rows.setdefault(day,{"day":day,"n":0,"v":0})
                m=progress.get(day)
                units=stats.get((d["id"],day))
                r.update(entregues=r["n"],levados=None,falhas=None,pendentes=None,status="Manual")
                if m:
                    r.update(levados=m["total"],falhas=m["failures"],pendentes=max(0,m["total"]-m["processed"]),status="Finalizado" if m["status"]=="finalizado" else "Em progresso")
                if units is not None:
                    delivered=sum(v=={"delivered"} for v in units.values())
                    failed=sum(v=={"failed"} for v in units.values())
                    pending=sum(v=={"pending"} for v in units.values())
                    r.update(levados=len(units),entregues=delivered,falhas=failed,pendentes=pending if delivered+failed+pending==len(units) else None)
                    if not m: r["status"]="Importado"
            result.append((d,[rows[day] for day in sorted(rows)]))
    return drivers,result

@app.get("/relatorios",response_class=HTMLResponse)
def reports(request:Request, start:str="",end:str="",motorista:list[int]|None=None):
    auth(request)
    today=str(date.today())
    start=start or today;end=end or today
    drivers,result=report_data(start,end,motorista or [])
    return render(request,"relatorios",drivers=drivers,result=result,start=start,end=end,selected=motorista or [])

@app.get("/relatorios/pdf")
def pdf(request:Request,start:str,end:str,motorista:list[int]|None=None):
    auth(request)
    _,result=report_data(start,end,motorista or [])
    buf=io.BytesIO()
    doc=SimpleDocTemplate(buf)
    styles=getSampleStyleSheet()
    story=[Paragraph("MV Entregas - Relatório de Entregas",styles["Title"]),Paragraph(f"Período: {start} a {end}",styles["Normal"]),Spacer(1,18)]
    grand_n=grand_v=0
    for i,(d,rows) in enumerate(result):
        if i:story.append(PageBreak())
        story.append(Paragraph(d["name"],styles["Heading2"]))
        data=[["Data","Levados","Entregues","Falhas","Pendentes","Status","Valor (R$)"]]
        n=v=0
        def total(key):
            return str(sum(r[key] for r in rows)) if all(r[key] is not None for r in rows) else "—"
        def show(value): return str(value) if value is not None else "—"
        for r in rows:
            n+=r["entregues"];v+=r["v"]
            data.append([r["day"],show(r["levados"]),str(r["entregues"]),show(r["falhas"]),show(r["pendentes"]),r["status"],f'{r["v"]/100:.2f}'])
        data.append(["TOTAL",total("levados"),str(n),total("falhas"),total("pendentes"),"",f"{v/100:.2f}"])
        grand_n+=n;grand_v+=v
        t=Table(data,repeatRows=1,colWidths=[70,55,65,48,65,80,75])
        t.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ffe600")),("GRID",(0,0),(-1,-1),.4,colors.grey),("PADDING",(0,0),(-1,-1),8)]))
        story.append(t)
    story.extend([Spacer(1,20),Paragraph(f"Total geral: {grand_n} pacotes - R$ {grand_v/100:.2f}",styles["Heading2"])])
    doc.build(story);buf.seek(0)
    return StreamingResponse(buf,media_type="application/pdf",headers={"Content-Disposition":"attachment; filename=mv-entregas-relatorio.pdf"})

from backup_restore import install as install_backup_restore
install_backup_restore(app, DB, auth, csrf, render)

from historico import install as install_historico
install_historico(app, db, auth, csrf, render)

from busca_pacotes import install as install_busca_pacotes
install_busca_pacotes(app, auth, render, DB)

from sincronizacao_pacotes import install as install_sync_pacotes
install_sync_pacotes(app, DB)


@app.get("/mapa", response_class=HTMLResponse)
def mapa(request: Request):
    auth(request)
    return render(request, "mapa", route_day=route_today())

# Importações de rotas por dia, independentes dos relatórios financeiros.
import json

def route_today():
    return str(datetime.utcnow() - timedelta(hours=3))[:10]

with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS route_imports (
      day TEXT NOT NULL, stage INTEGER NOT NULL CHECK(stage IN (1,2)),
      payload TEXT NOT NULL, PRIMARY KEY(day,stage))""")

@app.get("/arquivos", response_class=HTMLResponse)
def route_files(request: Request):
    auth(request)
    return render(request, "arquivos", route_day=route_today())

def normalize_routes(data, stage, day):
    if stage == 1:
        if not isinstance(data,dict) or data.get("versao") != 1 or data.get("data") != day:
            raise ValueError("Formato ou data do primeiro arquivo inválidos.")
        routes=data["rotas"]
    else:
        routes=data if isinstance(data,list) else data.get("rotas",[data])
        if isinstance(data,dict) and data.get("data") and data["data"] != day:
            raise ValueError("Data do complemento divergente.")
        if not isinstance(routes,list) or not routes:
            raise ValueError("O complemento deve conter pelo menos uma rota.")
    out=[]
    seen=set()
    for r in routes:
        rid=str(r["rota_id"] if stage==1 else r["id"])
        if rid in seen: raise ValueError("Rota duplicada.")
        seen.add(rid)
        for p in r["paradas"] if stage==1 else r["stops"]:
            if stage==1:
                ids=list(dict.fromkeys(str(x) for x in p["ids_pacotes"]))
                row=dict(numero=p["numero"],latitude=p["latitude"],longitude=p["longitude"],endereco=p.get("endereco"),quantidade=max(len(ids),int(p["quantidade_pacotes"])),ids=ids,statuses=[],rota=rid,motorista="")
            else:
                addr=p["address"]; geo=addr.get("geolocation") or {}
                units={str(u["id"]):str(u.get("status","pending")) for u in p["transportUnits"]}
                row=dict(numero=p["sequence"],latitude=geo.get("latitude"),longitude=geo.get("longitude"),endereco=addr.get("address_line"),quantidade=len(units),ids=list(units),statuses=list(units.values()),rota=rid,motorista=str(r.get("driver","")),cliente=(addr.get("contact") or {}).get("name"),referencia=addr.get("comment"),bairro=addr.get("neighborhood"),cep=addr.get("zip_code"),tipo_entrega=addr.get("delivery_preference"),tipos_local=(addr.get("location") or {}).get("types",[]),nome_local=(addr.get("location") or {}).get("name"),horarios=addr.get("location_hours") or {},status_rota=str(r.get("status","")))
            out.append(row)
            if len(out)>10000: raise ValueError("Limite de 10 mil registros.")
    if not out: raise ValueError("Arquivo sem paradas.")
    return out

def post_finalized_routes(c, raw, day):
    routes=raw if isinstance(raw,list) else raw.get("rotas",[raw])
    groups={}
    for r in routes:
        key=normalize_name(str(r.get("driver") or ""))
        if key: groups.setdefault(key,[]).append(r)
    posted=0; warnings=[]
    for key, rr in groups.items():
        matches=c.execute("SELECT d.id,d.rate_cents FROM ml_driver_links l JOIN drivers d ON d.id=l.driver_id WHERE l.source_name=?",(key,)).fetchall()
        if not matches:
            matches=[d for d in c.execute("SELECT id,name,rate_cents FROM drivers") if normalize_name(d["name"])==key]
        if not matches:
            import uuid
            cur=c.execute("INSERT INTO drivers(name,plate,cpf,rate_cents) VALUES(?,?,?,0)",(" ".join(str(rr[0]["driver"]).split()),"PENDENTE","ML-PENDENTE-"+uuid.uuid4().hex))
            matches=c.execute("SELECT id,rate_cents FROM drivers WHERE id=?",(cur.lastrowid,)).fetchall()
        if len(matches)!=1:
            warnings.append("Motorista sem cadastro único: "+str(rr[0].get("driver")))
            continue
        d=matches[0]; did=d["id"]
        c.execute("INSERT OR IGNORE INTO ml_driver_links(source_name,driver_id) VALUES(?,?)",(key,did))
        if not all(str(r.get("status","")).lower() in ("close","finished","finalized","completed","finalizado") for r in rr):
            continue
        if c.execute("SELECT 1 FROM deliveries WHERE driver_id=? AND day=? AND source!='route_file'",(did,day)).fetchone():
            warnings.append("Lançamento manual existente; confira antes de importar: "+str(rr[0].get("driver")))
            continue
        units={}
        for r in rr:
            for p in r.get("stops",[]):
                for u in p.get("transportUnits",[]):
                    units.setdefault(str(u["id"]),set()).add(str(u.get("status","")))
        if any(len(v)>1 for v in units.values()):
            warnings.append("Status conflitantes: "+str(rr[0].get("driver")))
            continue
        n=sum(v=={"delivered"} for v in units.values())
        prior=c.execute("SELECT id,rate_cents FROM deliveries WHERE driver_id=? AND day=? AND source='route_file'",(did,day)).fetchone()
        if prior:
            c.execute("UPDATE deliveries SET packages=?,rate_cents=? WHERE id=?",(n,prior["rate_cents"] or d["rate_cents"],prior["id"]))
        else:
            c.execute("INSERT INTO deliveries(driver_id,day,packages,rate_cents,source) VALUES(?,?,?,?, 'route_file')",(did,day,n,d["rate_cents"]))
        posted+=1
    return posted,warnings

def recover_driver_routes(c, driver_id):
    driver=c.execute("SELECT name FROM drivers WHERE id=?",(driver_id,)).fetchone()
    if not driver or not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='route_imports'").fetchone():
        return
    keys={normalize_name(driver["name"])}
    keys.update(r["source_name"] for r in c.execute("SELECT source_name FROM ml_driver_links WHERE driver_id=?",(driver_id,)))
    for rec in c.execute("SELECT day FROM route_imports WHERE stage=2").fetchall():
        day=rec["day"]
        routes=[r for r in normalized_financial_routes(route_rows(c,day)) if normalize_name(str(r.get("driver") or "")) in keys]
        if routes:
            post_finalized_routes(c,routes,day)

@app.post("/api/rotas/{day}/{stage:int}")
async def save_route_import(request: Request, day: date, stage: int):
    auth(request)
    csrf(request,request.headers.get("X-CSRF-Token"))
    return await import_route_snapshot(request, day, stage)

@app.post("/api/extensao/rotas/{day}/{stage:int}")
async def extension_route_import(request: Request, day: date, stage: int):
    expected = os.getenv("MV_PACKAGE_SYNC_TOKEN", "")
    provided = request.headers.get("X-MV-Package-Token", "")
    if not expected.strip() or not provided.strip() or not hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8")):
        raise HTTPException(401, "Token de sincronização inválido.")
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    if day not in (today, today - timedelta(days=1)):
        raise HTTPException(400, "Data fora da janela de sincronização.")
    return await import_route_snapshot(request, day, stage, automated=True)

async def import_route_snapshot(request: Request, day: date, stage: int, automated: bool = False):
    if stage not in (1,2): raise HTTPException(400,"Etapa inválida.")
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>20*1024*1024: raise HTTPException(413,"Arquivo muito grande.")
    try:
        parsed=json.loads(raw.decode("utf-8-sig"))
        rows=normalize_routes(parsed,stage,str(day))
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        raise HTTPException(400,"Arquivo inválido, data divergente ou estrutura incompleta.")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if stage==2 and not c.execute("SELECT 1 FROM route_imports WHERE day=? AND stage=1",(str(day),)).fetchone():
            raise HTTPException(409,"Importe primeiro a distribuição.")
        if automated:
            previous = c.execute("SELECT payload FROM route_imports WHERE day=? AND stage=?", (str(day), stage)).fetchone()
            if previous:
                prior_rows = json.loads(previous["payload"])
                if stage == 1 and prior_rows != rows:
                    raise HTTPException(409, "Distribuição já registrada; revisão manual necessária.")
                if stage == 2:
                    def unit_states(records):
                        result = {}
                        for row in records:
                            for index, shipment in enumerate(row["ids"]):
                                statuses = row.get("statuses") or []
                                result[(str(row["rota"]), str(shipment))] = statuses[index] if index < len(statuses) else ""
                        return result
                    before, after = unit_states(prior_rows), unit_states(rows)
                    if not before.keys() <= after.keys():
                        raise HTTPException(409, "Monitoramento incompleto: faltam pacotes já registrados.")
                    if any(status == "delivered" and after[key] != "delivered" for key, status in before.items()):
                        raise HTTPException(409, "Monitoramento desatualizado ou correção manual necessária.")
                    closed = {"close", "finished", "finalized", "completed", "finalizado"}
                    prior_closed = {str(row["rota"]) for row in prior_rows if str(row.get("status_rota", "")).lower() in closed}
                    if any(str(row["rota"]) in prior_closed and str(row.get("status_rota", "")).lower() not in closed for row in rows):
                        raise HTTPException(409, "Uma rota finalizada não pode ser reaberta automaticamente.")
        c.execute("INSERT INTO route_imports VALUES(?,?,?) ON CONFLICT(day,stage) DO UPDATE SET payload=excluded.payload",(str(day),stage,json.dumps(rows,ensure_ascii=False)))
        posted,warnings=post_finalized_routes(c,normalized_financial_routes(apply_route_status(c,str(day),rows)),str(day)) if stage==2 else (0,[])
    return {"ok":True,"lancamentos":posted,"avisos":warnings}



class RouteStatusEdit(BaseModel):
    route: str
    shipment: str
    status: str
    token: str

def ensure_route_status(c):
    c.execute("""CREATE TABLE IF NOT EXISTS route_status_edits (
      id INTEGER PRIMARY KEY, day TEXT NOT NULL, route TEXT NOT NULL,
      shipment TEXT NOT NULL, status TEXT NOT NULL, original TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")

def apply_route_status(c, day, rows):
    ensure_route_status(c)
    edits={(r["route"],r["shipment"]):r["status"] for r in c.execute(
        "SELECT route,shipment,status FROM route_status_edits WHERE day=? ORDER BY id",(day,))}
    ensure_route_closures(c)
    closed={r["route"] for r in c.execute("SELECT route FROM route_closures WHERE day=?",(day,))}
    for p in rows:
        if str(p["rota"]) in closed: p["status_rota"]="close"
        p["statuses"]=[edits.get((str(p["rota"]),str(sid)),status)
                       for sid,status in zip(p.get("ids") or [],p.get("statuses") or [])]
    return rows

@app.post("/api/rotas/{day}/status")
def edit_route_status(request: Request, day: date, edit: RouteStatusEdit):
    auth(request)
    csrf(request,edit.token)
    if edit.status not in ("delivered","failed","pending"):
        raise HTTPException(400,"Status inválido")
    with db() as c:
        rec=c.execute("SELECT payload FROM route_imports WHERE day=? AND stage=2",(str(day),)).fetchone()
        if not rec: raise HTTPException(404,"Importe o arquivo 2 primeiro")
        matches=[status for p in json.loads(rec["payload"]) if str(p["rota"])==edit.route
                 for sid,status in zip(p.get("ids") or [],p.get("statuses") or []) if str(sid)==edit.shipment]
        if len(matches)!=1: raise HTTPException(409,"Pacote inexistente ou duplicado na rota")
        ensure_route_status(c)
        c.execute("INSERT INTO route_status_edits(day,route,shipment,status,original) VALUES(?,?,?,?,?)",
                  (str(day),edit.route,edit.shipment,edit.status,matches[0]))
    return {"ok":True}


def ensure_route_closures(c):
    c.execute("""CREATE TABLE IF NOT EXISTS route_closures (
      day TEXT NOT NULL, route TEXT NOT NULL, closed_at TEXT DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(day,route))""")

def route_rows(c, day):
    rec=c.execute("SELECT payload FROM route_imports WHERE day=? AND stage=2",(day,)).fetchone()
    return apply_route_status(c,day,json.loads(rec["payload"])) if rec else []

def normalized_financial_routes(rows):
    groups={}
    for p in rows:
        rid=str(p["rota"])
        r=groups.setdefault(rid,dict(id=rid,driver=p.get("motorista",""),status=p.get("status_rota",""),stops=[]))
        r["stops"].append({"transportUnits":[{"id":sid,"status":status} for sid,status in zip(p.get("ids",[]),p.get("statuses",[]))]})
    return list(groups.values())

@app.get("/rotas", response_class=HTMLResponse)
def routes_page(request: Request, day: str="", notice: str=""):
    auth(request)
    day=str(date.fromisoformat(day or route_today()))
    with db() as c:
        rows=route_rows(c,day)
        routes=normalized_financial_routes(rows)
    result=[]
    for r in routes:
        units={}
        for p in r["stops"]:
            for u in p["transportUnits"]: units.setdefault(str(u["id"]),set()).add(u["status"])
        closed=str(r["status"]).lower() in ("close","finished","finalized","completed","finalizado")
        result.append(dict(id=r["id"],name=r["driver"],closed=closed,status="Finalizada" if closed else "Em andamento" if str(r["status"]).lower() in ("active","in_progress","started","em_progresso") else "Pendente",total=len(units),delivered=sum(v=={"delivered"} for v in units.values()),failed=sum(v=={"failed"} for v in units.values()),pending=sum(v=={"pending"} for v in units.values())))
    return render(request,"rotas",day=day,routes=result,notice=notice)

@app.post("/rotas/finalizar")
def finalize_route(request: Request, day: date=Form(...), route: str=Form(...), token: str=Form(...)):
    auth(request)
    csrf(request,token)
    day=str(day)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        rows=route_rows(c,day)
        selected=[p for p in rows if str(p["rota"])==route]
        if not selected: raise HTTPException(404,"Rota não encontrada")
        ensure_route_closures(c)
        c.execute("INSERT OR IGNORE INTO route_closures(day,route) VALUES(?,?)",(day,route))
        for p in selected: p["status_rota"]="close"
        posted,warnings=post_finalized_routes(c,normalized_financial_routes(rows),day)
        if warnings: raise HTTPException(409,"; ".join(warnings))
        c.execute("INSERT INTO audit(action,details) VALUES(?,?)",("finalizar_rota",day+" "+route))
    return RedirectResponse("/rotas?day="+day+"&notice=finalizada",303)

@app.get("/score", response_class=HTMLResponse)
def score(request: Request, start: str = "", end: str = "", aba: str = "motoristas", q: str = ""):
    auth(request)
    today=date.fromisoformat(route_today())
    start=start or str(today.replace(day=1))
    end=end or str(today)
    try:
        if date.fromisoformat(start)>date.fromisoformat(end): raise ValueError()
    except ValueError:
        raise HTTPException(400,"Período inválido")
    aba="clientes" if aba=="clientes" else "motoristas"
    def key(v):
        return " ".join(unicodedata.normalize("NFC",str(v or "")).casefold().split())
    groups={}
    units={}
    with db() as c:
        for rec in c.execute("SELECT day,payload FROM route_imports WHERE stage=2 AND day BETWEEN ? AND ?",(start,end)):
            for p in apply_route_status(c,rec["day"],json.loads(rec["payload"])):
                name=str(p.get("cliente" if aba=="clientes" else "motorista") or "").strip()
                addr=str(p.get("endereco") or "").strip() if aba=="clientes" else ""
                if not name or (aba=="clientes" and not addr): continue
                k=(key(name),key(addr),key(p.get("cep")) if aba=="clientes" else "")
                if aba=="motoristas" and str(p.get("status_rota","")).lower() not in ("close","finished","finalized","completed","finalizado"): continue
                g=groups.setdefault(k,dict(nome=name,endereco=addr,entregues=0,falhas=0,pendentes=0,incertos=0))
                for sid,status in zip(p.get("ids") or [],p.get("statuses") or []):
                    if sid:
                        units.setdefault((rec["day"],str(sid)),set()).add((k,status))
    for values in units.values():
        if len(values)!=1:
            for k in {k for k,status in values}: groups[k]["incertos"]+=1
            continue
        k,status=next(iter(values))
        g=groups[k]
        field={"delivered":"entregues","failed":"falhas","pending":"pendentes"}.get(status,"incertos")
        g[field]+=1
    rows=[]
    for g in groups.values():
        n=g["entregues"]+g["falhas"]
        g["total"]=n+g["pendentes"]
        denom=g["total"] if aba=="motoristas" else n
        g["score"]=round(100*g["entregues"]/denom,1) if denom else None
        v=g["score"]
        g["classe"]="Histórico insuficiente" if n<5 else "Excelente" if v>=95 else "Bom" if v>=85 else "Regular" if v>=60 else "Atenção"
        if key(q) in key(g["nome"]+" "+g["endereco"]): rows.append(g)
    rows.sort(key=lambda g:(g["score"] is None,-(g["score"] or 0),-g["total"],g["nome"]))
    return render(request,"score",rows=rows,start=start,end=end,aba=aba,q=q[:200])

@app.get("/clientes", response_class=HTMLResponse)
def clientes(request: Request, q: str = "", filtro: str = ""):
    auth(request)
    def chave(value):
        return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().split())
    grupos = {}
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS customer_phones (name_key TEXT PRIMARY KEY, phone TEXT NOT NULL)")
        telefones = dict(c.execute("SELECT name_key,phone FROM customer_phones").fetchall())
        for registro in c.execute("SELECT day,payload FROM route_imports WHERE stage=2 ORDER BY day DESC"):
            for p in json.loads(registro["payload"]):
                nome = str(p.get("cliente") or "").strip()
                endereco = str(p.get("endereco") or "").strip()
                if not nome or not endereco:
                    continue
                grupo = grupos.setdefault(chave(nome), {"nome": nome, "enderecos": {}})
                k = (chave(endereco), chave(p.get("bairro")), chave(p.get("cep")))
                item = grupo["enderecos"].setdefault(k, {"endereco": endereco, "bairro": p.get("bairro"), "cep": p.get("cep"), "entregue": False})
                item["entregue"] = item["entregue"] or "delivered" in (p.get("statuses") or [])
                ids = item.setdefault("ids_entregues", set())
                ids.update(str(sid) for sid, status in zip(p.get("ids") or [], p.get("statuses") or []) if sid and status == "delivered")
    lista = []
    busca = chave(q[:200])
    for grupo in grupos.values():
        enderecos = sorted(grupo["enderecos"].values(), key=lambda e: chave(e["endereco"]))
        telefone = telefones.get(chave(grupo["nome"]), "")
        if filtro == "com" and not telefone or filtro == "sem" and telefone:
            continue
        if busca and busca not in chave(telefone) and busca not in chave(grupo["nome"]) and not any(busca in chave(" ".join(str(e.get(k) or "") for k in ("endereco","bairro","cep"))) for e in enderecos):
            continue
        total = len(set().union(*(e["ids_entregues"] for e in enderecos)))
        for e in enderecos:
            e["total_entregues"] = len(e.pop("ids_entregues"))
        lista.append({"nome": grupo["nome"], "enderecos": enderecos, "total_entregues": total, "telefone": telefone, "chave": chave(grupo["nome"])})
    lista.sort(key=lambda g: chave(g["nome"]))
    return render(request, "clientes", clientes=lista, q=q[:200], total_clientes=len(grupos), filtro=filtro)

@app.post("/clientes/telefone")
def cliente_telefone(request: Request, nome: str = Form(...), phone: str = Form(""), token: str = Form(...)):
    auth(request)
    csrf(request, token)
    key = " ".join(unicodedata.normalize("NFC", nome).casefold().split())
    digits = re.sub(r"\D", "", phone)
    if not key or len(key)>250 or (phone.strip() and not (10<=len(digits)<=15 and re.fullmatch(r"[+\d ()-]+", phone.strip()))):
        raise HTTPException(400, "Nome ou telefone inválido.")
    with db() as c:
        exists = any(" ".join(unicodedata.normalize("NFC", str(p.get("cliente") or "")).casefold().split()) == key for r in c.execute("SELECT payload FROM route_imports WHERE stage=2") for p in json.loads(r["payload"]))
        if not exists:
            raise HTTPException(404, "Cliente não encontrado.")
        c.execute("CREATE TABLE IF NOT EXISTS customer_phones (name_key TEXT PRIMARY KEY, phone TEXT NOT NULL)")
        if digits:
            c.execute("INSERT INTO customer_phones VALUES (?,?) ON CONFLICT(name_key) DO UPDATE SET phone=excluded.phone", (key,phone.strip()))
        else:
            c.execute("DELETE FROM customer_phones WHERE name_key=?", (key,))
    return RedirectResponse("/clientes", status_code=303)

def agency_reconciliation(c, day, first, second):
    c.execute("CREATE TABLE IF NOT EXISTS agency_checks(day TEXT, route TEXT, shipment TEXT, status TEXT, PRIMARY KEY(day,route,shipment))")
    closed=bool(first and second) and all(str(p.get("status_rota","")).lower() in ("close","finished","finalized","completed","finalizado") for p in second)
    actual={str(s) for p in second for s in p["ids"]}
    checks={(r["route"],r["shipment"]):r["status"] for r in c.execute("SELECT route,shipment,status FROM agency_checks WHERE day=?",(day,))}
    # Different identifier namespaces prevent inferring physical absence from an ID mismatch.
    for p in first:
        p["agency_statuses"]=[("pending" if not closed or str(s) in actual else checks.get((str(p["rota"]),str(s)),"review")) for s in p["ids"]]
    return closed

@app.post("/api/agency-check/{day}")
def agency_check(request: Request, day: date, edit: RouteStatusEdit):
    auth(request); csrf(request,edit.token)
    if edit.status not in ("missing","review"): raise HTTPException(400,"Status inválido")
    with db() as c:
        stages={r["stage"]:json.loads(r["payload"]) for r in c.execute("SELECT stage,payload FROM route_imports WHERE day=?",(str(day),))}
        first=stages.get(1,[]); second=apply_route_status(c,str(day),stages.get(2,[]))
        if not agency_reconciliation(c,str(day),first,second): raise HTTPException(409,"Finalize todas as rotas primeiro")
        matches=[p for p in first if str(p["rota"])==edit.route and edit.shipment in p["ids"]]
        if len(matches)!=1 or any(edit.shipment in p["ids"] for p in second): raise HTTPException(409,"Pacote vinculado ou identificação ambígua")
        c.execute("INSERT INTO agency_checks VALUES(?,?,?,?) ON CONFLICT(day,route,shipment) DO UPDATE SET status=excluded.status",(str(day),edit.route,edit.shipment,edit.status))
    return {"ok":True}

@app.get("/api/rotas/{day}")
def read_route_import(request: Request, day: date):
    auth(request)
    with db() as c:
        stages={r["stage"]:json.loads(r["payload"]) for r in c.execute("SELECT stage,payload FROM route_imports WHERE day=?",(str(day),))}
        if 2 in stages: stages[2]=apply_route_status(c,str(day),stages[2])
        closed=agency_reconciliation(c,str(day),stages.get(1,[]),stages.get(2,[]))
    first=stages.get(1,[]); second=stages.get(2,[])
    # Match only unique shared IDs or unique exact sequence and coordinates.
    def key(p):
        try:
            if p["latitude"] is None or p["longitude"] is None: return None
            return (str(p["numero"]),float(p["latitude"]),float(p["longitude"]))
        except (ValueError,TypeError,KeyError): return None
    by_id={}; by_key={}; first_keys={}
    for j,q in enumerate(second):
        for sid in q["ids"]: by_id.setdefault(sid,set()).add(j)
        k=key(q)
        if k is not None: by_key.setdefault(k,set()).add(j)
    for p in first:
        k=key(p)
        if k is not None: first_keys[k]=first_keys.get(k,0)+1
    matches={}
    for i,p in enumerate(first):
        candidates=set().union(*(by_id.get(s,set()) for s in p["ids"]))
        k=key(p)
        if not candidates and k is not None and first_keys[k]==1:
            candidates=by_key.get(k,set())
        if len(candidates)==1: matches[i]=next(iter(candidates))
    counts={}
    for j in matches.values(): counts[j]=counts.get(j,0)+1
    # Reconcile extra stops (sequence zero) only when the address and count
    # identify a unique unmatched pair in both directions.
    def address_key(p):
        return " ".join(re.sub(r"[^\w]+"," ",unicodedata.normalize("NFKC",str(p.get("endereco") or "")).casefold()).split())
    zero_candidates={}
    ambiguous_zero=set()
    reconciled_zero=set()
    for i,p in enumerate(first):
        if i in matches: continue
        addr=address_key(p)
        if not addr or not re.search(r"\d",addr): continue
        candidates=[j for j,q in enumerate(second) if str(q.get("numero"))=="0" and j not in counts and q.get("motorista") and address_key(q)==addr and p.get("quantidade")==q.get("quantidade")]
        if candidates: zero_candidates[i]=candidates
    for i,js in zero_candidates.items():
        if len(js)==1 and sum(js[0] in other for other in zero_candidates.values())==1:
            matches[i]=js[0]; counts[js[0]]=1
            reconciled_zero.add(i)
        else: ambiguous_zero.add(i)
    used=set(); result=[]
    for i,p in enumerate(first):
        j=matches.get(i)
        if j is not None and counts[j]==1:
            q=second[j]; used.add(j)
            merged={**p,**q,"numero":p["numero"],"rota_inicial":p["rota"],"ids_iniciais":p["ids"],"numero_complemento":q["numero"]}
            if i in reconciled_zero: merged["conciliacao_zero"]=True
            if q["latitude"] is None: merged["latitude"]=p["latitude"]
            if q["longitude"] is None: merged["longitude"]=p["longitude"]
            result.append(merged)
        else:
            # Unmatched stops are possible shortages, not proof of physical loss.
            statuses=p["agency_statuses"]
            if i in ambiguous_zero:
                statuses=["review" for _ in p["ids"]]
            elif second and all(q.get("motorista") for q in second) and not any(by_id.get(s) for s in p["ids"]) and j is None and (key(p) is None or not by_key.get(key(p))):
                statuses=["missing" if st in ("pending","review") else st for st in statuses]
            result.append({**p,"statuses":statuses,"agency_check":closed})
    # Keep unmatched complement records visible without claiming a match.
    for j,q in enumerate(second):
        if j not in used: result.append({**q,"sem_correspondencia":True})
    return {"progress":50*len(stages),"paradas":result,"sem_correspondencia":len(second)-len(used),"primeiras_sem_complemento":len(first)-len(used) if second else 0}

