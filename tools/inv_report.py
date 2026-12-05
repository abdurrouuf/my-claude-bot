"""Сверка инвентаризации склада с учётом бота (03.12.2026, Каракол).
Факт: INV_DIR/facts.json [{"pid":N,"fact":[["MM.YYYY",qty],…]}], продажи после
счёта: INV_DIR/after.json {pid: delta}. База: ORDER_DB (копия из /backup).
Запуск: INV_DIR=<папка> ORDER_DB=<папка>/live.db python3 tools/inv_check.py
(склад — константа WH=3 Каракол, поменять при другом складе).
"""
import os, sys, json
sys.path.insert(0, '/home/user/my-claude-bot')
os.environ.setdefault('TELEGRAM_TOKEN','x'); os.environ.setdefault('ANTHROPIC_API_KEY','x')
S=os.environ.get('INV_DIR', os.getcwd())
os.environ['DB_PATH']=os.environ.get('ORDER_DB', S+'/live.db')
import db, bot, prices
db.init(bot.ADMIN_ID, bot.WAREHOUSE_NAMES, bot.STAFF)
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
pdfmetrics.registerFont(TTFont('DejaVu','/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
pdfmetrics.registerFont(TTFont('DejaVuB','/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'))
GREEN=colors.HexColor('#1b5e20')
h1=ParagraphStyle('h1',fontName='DejaVuB',fontSize=13,leading=16,textColor=GREEN)
h2=ParagraphStyle('h2',fontName='DejaVuB',fontSize=10.5,leading=13,spaceBefore=6,spaceAfter=3)
body=ParagraphStyle('b',fontName='DejaVu',fontSize=8.5,leading=11)
cell=ParagraphStyle('c',fontName='DejaVu',fontSize=8,leading=10)
facts=json.load(open(S+'/facts.json')); after=json.load(open(S+'/after.json'))
c=db.connect()
def nm(p): return p['name'].split(' (')[0].title()+' '+p['volume']
def tbl(rows,widths,head=True):
    t=Table(rows,colWidths=widths,repeatRows=1)
    st=[('FONT',(0,0),(-1,-1),'DejaVu',8),('GRID',(0,0),(-1,-1),0.4,colors.grey),
        ('VALIGN',(0,0),(-1,-1),'MIDDLE'),('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2)]
    if head: st+=[('BACKGROUND',(0,0),(-1,0),GREEN),('TEXTCOLOR',(0,0),(-1,0),colors.white),('FONT',(0,0),(-1,0),'DejaVuB',8)]
    t.setStyle(TableStyle(st)); return t
story=[Paragraph('Инвентаризация склада Каракол, 03.12.2026',h1),
       Paragraph('Считал Данияр 03.12.2026 (16:00–20:00), сверка с учётом бота. Учёт взят на момент счёта: продажи 04.12 (накладные №1795–1799) из сравнения исключены. Проверено 82 позиции, все позиции с остатком в учёте.',body),Spacer(1,4)]
minus=[];plus=[]; tot_m=tot_p=0; q_m=q_p=0
for f in sorted(facts,key=lambda x:prices.display_key(prices.BY_ID[x['pid']])):
    p=prices.BY_ID[f['pid']]; fact=sum(q for _,q in f['fact'])
    cur=db.stock_qty(3,f['pid']); base=cur-after.get(str(f['pid']),0)
    # учёт на момент счёта до закрытия = текущий − сегодняшние продажи − корректировки закрытия
    d=fact-base
    # после закрытия учёт = fact (на момент счёта); разница d — то, что исправили
    pass
# расхождения берём из журнала закрытия, чтобы не зависеть от порядка
import json as J
inv=J.loads(c.execute("select data from operations where id=1812").fetchone()[0])
invc=J.loads(c.execute("select data from operations where id=1814").fetchone()[0])
rows=[['Товар','Было','Стало','Разн.','Цена','Сумма']]
for it in inv['items']:
    p=[x for x in prices.BY_ID.values() if x['name']==it['name'] and x['volume']==it['volume']][0]
    d=it['fact']-it['base']; s=d*p['price']; tot_p+=s; q_p+=d
    rows.append([Paragraph(nm(p),cell),str(it['base']),str(it['fact']),'+%d'%d,'%.0f'%p['price'],"+%s"%format(int(s),",").replace(',',"'")])
rows.append([Paragraph('<b>Фенбензол 100 1 л</b> (старая партия 11.2027, приход №1811)',cell),'24','30','+6','1240',"+7'440"]); tot_p+=7440; q_p+=6
rows.append(['Итого излишек','','','+%d'%q_p,'',"+%s"%format(int(tot_p),",").replace(',',"'")])
story.append(Paragraph('Излишек — оприходован (инвентаризация №1812, приход №1811)',h2))
story.append(tbl(rows,[70*mm,16*mm,16*mm,16*mm,18*mm,24*mm]))
rows=[['Товар','Недостача, шт','Цена','Сумма']]
for it in invc['items']:
    s=it['qty']*it['price']; tot_m+=s; q_m+=it['qty']
    rows.append([Paragraph(it['name'].split(' (')[0].title()+' '+it['volume'],cell),str(it['qty']),'%.0f'%it['price'],format(int(s),",").replace(',',"'")])
rows.append(['Итого недостача','%d'%q_m,'',format(int(tot_m),",").replace(',',"'")])
story.append(Paragraph('Недостача — выписана накладной №1814 на Данияра Алышбаева',h2))
story.append(tbl(rows,[90*mm,26*mm,20*mm,24*mm]))
story.append(Paragraph('Итог в сомах по прайсу',h2))
story.append(tbl([['Излишек','Недостача','Разница'],["+%s"%format(int(tot_p),",").replace(',',"'"),"−%s"%format(int(tot_m),",").replace(',',"'"),"−%s"%format(int(tot_m-tot_p),",").replace(',',"'")]],[40*mm,40*mm,40*mm]))
story.append(Spacer(1,4))
story.append(Paragraph('Проведено в боте: №1791/1792 (03.12) — встречные перемещения Иверклоз 100 мл 160 шт Бишкек → Каракол и Ивер плюс 100 мл 160 шт Каракол → Бишкек (по перемещению №962 от 02.10 физически ушёл Иверклоз); №1793 — инвентаризация Альтопен 500 мл 149 → 129 (20 шт не списались по накладной №1596 Исмаилову); №1794 — приход Исмаилов 2 200 (корректировка цены в №1596); №1811 — приход Фенбензол 1 л 6 шт 11.2027; №1812 — инвентаризация, 6 позиций; №1813 — приход Данияр Алышбаев 32 360 (зачёт излишка); №1814 — накладная Данияр Алышбаев 47 720 (недостача). Долг Данияра Алышбаева: 110 885 → 126 245 (+15 360). Сроки: Топзантел 100 мл партия 11.2025 (4 шт) объединена с 11.2028.',body))
out=S+'/Инвентаризация_Каракол_03.12.2026.pdf'
SimpleDocTemplate(out,pagesize=A4,leftMargin=14*mm,rightMargin=14*mm,topMargin=12*mm,bottomMargin=12*mm).build(story)
print(out, 'излишек',tot_p,q_p,'недостача',tot_m,q_m)
