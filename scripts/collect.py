#!/usr/bin/env python3
"""Collect solicitation candidates only. Never treats catalog labels as verification."""
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from urllib.parse import urljoin
from datetime import date
from pathlib import Path
import calendar, json, re, time

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data' / 'releases.json'
INDEX = 'https://www.findmecomics.com/solicitations'
PUBLISHERS = {
 'marvel-comics':'Marvel','dc-comics':'DC','image-comics':'Image','dark-horse-comics':'Dark Horse',
 'boom-studios':'BOOM!','idw-publishing':'IDW','dynamite-entertainment':'Dynamite',
 'oni-press':'Oni Press','titan-comics':'Titan','valiant-comics':'Valiant','archie-comics':'Archie',
 'mad-cave-studios':'Mad Cave','dstlry':'DSTLRY','vault-comics':'Vault'
}
EXCLUDE = re.compile(r'facsimile|omnibus|annual|one[- ]shot|special|manga|graphic novel|\bTPB\b|\bHC\b|collection|reprint|new printing|trade paperback', re.I)
MONTHS = {m.lower():i for i,m in enumerate(calendar.month_abbr) if m}

class Links(HTMLParser):
 def __init__(self): super().__init__(); self.items=[]; self.cur=None
 def handle_starttag(self, tag, attrs):
  if tag=='a':
   d=dict(attrs); self.cur={'href':d.get('href',''),'text':''}; self.items.append(self.cur)
 def handle_data(self, data):
  if self.cur is not None: self.cur['text'] += data
 def handle_endtag(self, tag):
  if tag=='a': self.cur=None

def fetch(url):
 req=Request(url,headers={'User-Agent':'PanelWatch research prototype/1.0'})
 with urlopen(req,timeout=30) as r: return r.read().decode('utf-8','replace')

def months_between(start,end):
 y,m=start.year,start.month
 while (y,m)<=(end.year,end.month):
  yield y,m
  m+=1
  if m==13: y,m=y+1,1

def two_month_end(today):
 y,m=today.year,today.month+2
 while m>12: y,m=y+1,m-12
 return date(y,m,calendar.monthrange(y,m)[1])

def main():
 today=date.today(); end=two_month_end(today)
 index=fetch(INDEX); links=Links(); links.feed(index)
 targets=[]
 for y,m in months_between(today,end):
  prefix=f'/solicitations/{y}-{m:02d}/'
  for item in links.items:
   href=item['href']
   if prefix in href and item['text'].strip():
    slug=href.rstrip('/').split('/')[-1]
    targets.append((urljoin(INDEX,href),PUBLISHERS.get(slug,item['text'].strip())))
 targets=list(dict.fromkeys(targets))
 found={}; errors=[]
 pattern=re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>(?:\s|<[^>]*>)*NEW\s*#1(?:\s|<[^>]*>)*Wed,\s*([A-Za-z]+)\s+(\d{1,2})\s*\$([0-9]+(?:\.[0-9]{2})?)',re.I|re.S)
 for url,publisher in targets:
  try:
   raw=fetch(url)
   for match in pattern.finditer(raw):
    title=' '.join(re.sub(r'<[^>]+>',' ',match.group(2)).split()).strip()
    title=re.sub(r'\s+#?1$','',title,flags=re.I)+' #1'
    if EXCLUDE.search(title): continue
    mon=next((v for k,v in MONTHS.items() if match.group(3).lower().startswith(k)),None)
    if not mon: continue
    # Solicitation pages are grouped by order month; release date is usually in same calendar year.
    yy=int(re.search(r'/solicitations/(\d{4})-',url).group(1))
    if mon < int(re.search(r'/solicitations/\d{4}-(\d{2})/',url).group(1)) and mon==1: yy+=1
    try: release=date(yy,mon,int(match.group(4)))
    except ValueError: continue
    if not (today <= release <= end): continue
    key=(publisher,title,release.isoformat())
    found[key]={'id':'candidate_'+str(abs(hash(key))),'title':title,'publisher':publisher,'date':release.isoformat(),
      'release_date':release.isoformat(),'price':float(match.group(5)),'writer':'','artist':'','covers':'','ratio':'',
      'hype':5,'invest':5,'hype_score':5,'investment_score':5,'scores_confidence':'low',
      'status':'review','verification_status':'candidate','paid':'',
      'notes':'Automatikus katalógusjelölt. A valódi ongoing/minisorozat-indítást, a one-shot/special státuszt, az alkotókat és a borítókat kézzel ellenőrizni kell.',
      'source':urljoin(INDEX,match.group(1)),'source_url':urljoin(INDEX,match.group(1)),
      'sourceType':'FindMeComics / Metron-derived listing','checked_at':today.isoformat(),
      'first_appearance':'unverified','actual_sales':[],'reviewRequired':True,'demo':False}
  except Exception as exc: errors.append({'publisher':publisher,'url':url,'error':str(exc)[:240]})
  time.sleep(.2)
 payload={'schemaVersion':1,'updatedAt':time.strftime('%Y-%m-%dT%H:%M:%S%z'),'windowStart':today.isoformat(),
  'windowEnd':end.isoformat(),'source':'FindMeComics solicitation listings (catalog attribution should be checked at source)',
  'candidateCount':len(found),'errors':errors,'comics':list(found.values()),
  'note':'Minden automatikusan gyűjtött rekord jelölt. Befektetési pontszámok alapértékek, nem ajánlások; lezárt eladási adat nincs automatikusan gyűjtve.'}
 OUT.parent.mkdir(exist_ok=True); OUT.write_text(json.dumps(payload,ensure_ascii=False,indent=2),'utf-8')
 print(f"Wrote {len(found)} candidates to {OUT}; errors: {len(errors)}")

if __name__=='__main__': main()
