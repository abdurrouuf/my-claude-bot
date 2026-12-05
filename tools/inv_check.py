"""Сверка инвентаризации склада с учётом бота (03.12.2026, Каракол).
Факт: INV_DIR/facts.json [{"pid":N,"fact":[["MM.YYYY",qty],…]}], продажи после
счёта: INV_DIR/after.json {pid: delta}. База: ORDER_DB (копия из /backup).
Запуск: INV_DIR=<папка> ORDER_DB=<папка>/live.db python3 tools/inv_check.py
(склад — константа WH=3 Каракол, поменять при другом складе).
"""
import os, sys, json
os.environ.setdefault("TELEGRAM_TOKEN","x"); os.environ.setdefault("ANTHROPIC_API_KEY","x")
S=os.environ.get("INV_DIR", os.getcwd())
os.environ["DB_PATH"]=os.environ.get("ORDER_DB", S+"/live.db"); sys.path.insert(0,"/home/user/my-claude-bot")
import db, bot, prices
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from datetime import datetime
db.init(bot.ADMIN_ID, bot.WAREHOUSE_NAMES, bot.STAFF)
pdfmetrics.registerFont(TTFont("DV","/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
pdfmetrics.registerFont(TTFont("DVB","/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"))
WH=3
facts=json.load(open(S+"/facts.json",encoding="utf-8"))
facts.sort(key=lambda f: prices.display_key(prices.BY_ID[f["pid"]]))
cell=ParagraphStyle("c",fontName="DV",fontSize=9,leading=11)
cellb=ParagraphStyle("cb",fontName="DVB",fontSize=9,leading=11)
hdr=["№","Товар","Факт","Учёт","Разн.","Срок факт","Срок учёт","Сроки"]
import os
AFTER=json.load(open(os.path.dirname(os.path.abspath(__file__))+"/after.json")) if os.path.exists(os.path.dirname(os.path.abspath(__file__))+"/after.json") else {}
rows=[hdr]; styles=[]; n_ok=n_diff=n_exp=0
for i,f in enumerate(facts,1):
    p=prices.BY_ID[f["pid"]]; name=f"{p['name'].split(' (')[0].title()} {p['volume']}"
    fact_q=sum(q for _,q in f["fact"]); acc=[(b["expiry"],b["qty"]) for b in db.product_batches_of(WH,f["pid"]) if b["qty"]]
    acc_q=sum(q for _,q in acc)-AFTER.get(str(f["pid"]),0); d=fact_q-acc_q
    fe=sorted(set(e for e,_ in f["fact"] if e!="?")); ae=sorted(set(e for e,_ in acc))
    exp_ok = (fe==ae) or not fe or not ae
    fact_s=("; ".join(f"{e} — {q}" for e,q in f["fact"]) if len(f["fact"])>1 else (f["fact"][0][0] if f["fact"] else "—")).replace("?","не указан")
    acc_s="; ".join(f"{e} — {q}" for e,q in acc) if len(acc)>1 else (ae[0] if ae else "—")
    rows.append([str(i),Paragraph(name,cell),str(fact_q),str(acc_q),
                 Paragraph(("<b>%+d</b>"%d) if d else "0",cell),Paragraph(fact_s,cell),Paragraph(acc_s,cell),
                 Paragraph("✓" if exp_ok else "<b>≠</b>",cell)])
    r=len(rows)-1
    if d: styles.append(("BACKGROUND",(0,r),(-1,r),colors.HexColor("#FFF3CD"))); n_diff+=1
    else: n_ok+=1
    if not exp_ok: styles.append(("BACKGROUND",(5,r),(7,r),colors.HexColor("#F8D7DA"))); n_exp+=1
t=Table(rows,colWidths=[8*mm,50*mm,13*mm,13*mm,13*mm,30*mm,30*mm,17*mm],repeatRows=1)
t.setStyle(TableStyle([("FONT",(0,0),(-1,-1),"DV",9),("FONT",(0,0),(-1,0),"DVB",9),
 ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1b5e20")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
 ("GRID",(0,0),(-1,-1),0.4,colors.grey),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ALIGN",(2,1),(4,-1),"CENTER")]+styles))
now=datetime.now().strftime("%d.%m.%Y")
title=ParagraphStyle("t",fontName="DVB",fontSize=13,leading=16); sub=ParagraphStyle("s",fontName="DV",fontSize=9,leading=12,textColor=colors.HexColor("#555555"))
story=[Paragraph(f"Инвентаризация Каракол — сверка с учётом, {now}",title),
       Paragraph(f"Позиций проверено: {len(facts)} из 82 · совпало: {n_ok} · расхождения по штукам: {n_diff} · расхождения по срокам: {n_exp}. Разн. = факт − учёт.",sub),Spacer(1,4*mm),t]
out=S+"/Сверка_Каракол.pdf"
SimpleDocTemplate(out,pagesize=A4,leftMargin=12*mm,rightMargin=12*mm,topMargin=12*mm,bottomMargin=12*mm).build(story)
print(out, "| проверено", len(facts), "совпало", n_ok, "расх. шт", n_diff, "расх. сроки", n_exp)
