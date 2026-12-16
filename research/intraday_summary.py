import pickle,sys,os,pandas as pd
sys.path.insert(0,os.path.dirname(__file__))
from intraday_study import stats, SPLIT
tf=sys.argv[1]
r=pickle.load(open(f'data_backtest/intraday/grid_{tf}.pkl','rb'))
rows=[]
for k,tr in r.items():
    a=stats([t for t in tr if t["time"]<SPLIT]); b=stats([t for t in tr if t["time"]>=SPLIT])
    rows.append(dict(fam=k[0],cfg=k,**{"t_"+x:y for x,y in a.items()},**{"v_"+x:y for x,y in b.items()}))
df=pd.DataFrame(rows); pd.set_option('display.width',250)
print(df.sort_values('t_pf',ascending=False).groupby('fam').head(2).sort_values('fam').to_string())
