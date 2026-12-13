import requests, re
UA={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
def show(name,url,ref=None,n=600):
    h=dict(UA); 
    if ref: h["Referer"]=ref
    try:
        r=requests.get(url,headers=h,timeout=20)
        r.encoding=r.apparent_encoding if 'gtimg' not in url and 'sina' not in url else 'gbk'
        print(f"### {name} [{r.status_code}] {url}\n{r.text[:n]}\n")
    except Exception as e: print(f"### {name} ERR {e}\n")
c="513650"
show("tencent jj","https://qt.gtimg.cn/q=jj513650,jj159655","https://gu.qq.com/")
show("tencent etf","https://qt.gtimg.cn/q=sh513650","https://gu.qq.com/",900)
show("sina f_","https://hq.sinajs.cn/list=f_513650,f_159655","https://finance.sina.com.cn/")
show("em lsjz","https://api.fund.eastmoney.com/f10/lsjz?fundCode=513650&pageIndex=1&pageSize=2","https://fundf10.eastmoney.com/")
show("em push2 stock","https://push2.eastmoney.com/api/qt/stock/get?secid=1.513650&fields=f43,f57,f58,f60,f86,f441,f442,f443,f444,f445,f446,f447,f448","https://quote.eastmoney.com/")
show("em push2 clist","https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=5&po=1&np=1&fltt=2&invt=2&fid=f3&fs=b:MK0021&fields=f12,f14,f2,f441","https://quote.eastmoney.com/")
show("fundgz","https://fundgz.1234567.com.cn/js/513650.js","https://fund.eastmoney.com/")
show("fundmobapi","https://fundmobapi.eastmoney.com/FundMNewApi/FundMNFInfo?pageIndex=1&pageSize=5&plat=Android&appType=ttjj&product=EFund&Version=1&deviceid=x&Fcodes=513650,159655")
show("nikkei summary","https://indexes.nikkei.co.jp/en/nkave/archives/summary",None,300)
html=requests.get("https://indexes.nikkei.co.jp/en/nkave/archives/summary",headers=UA,timeout=20).text
for k in ["PER","PBR","Dividend","per","pbr"]:
    for m in list(re.finditer(k,html))[:3]: print(k, repr(html[max(0,m.start()-200):m.start()+300]))
show("nikkei top","https://indexes.nikkei.co.jp/en/nkave/index/profile?idx=nk225",None,300)
html=requests.get("https://indexes.nikkei.co.jp/en/nkave/index/profile?idx=nk225",headers=UA,timeout=20).text
for k in ["PER","PBR","Dividend Yield"]:
    for m in list(re.finditer(k,html))[:2]: print(k, repr(html[max(0,m.start()-150):m.start()+400]))
