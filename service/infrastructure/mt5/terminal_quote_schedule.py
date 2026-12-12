"""Read optional read-only MT5 quote-session exports."""
from __future__ import annotations
import hashlib, os, re, time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

def _unknown(symbol, server, timezone_name, reason):
    return {"state":"unknown", "symbol":symbol, "server":server if isinstance(server,str) else None,
            "timezone":timezone_name if isinstance(timezone_name,str) else None, "sessions":[],
            "source":"mt5:mql5-session", "revision":"unavailable", "reason":reason}

def read_terminal_quote_schedule(symbol, server=None, timezone_name=None):
    directory=os.environ.get("MT5_QUOTE_SCHEDULE_DIR")
    if not directory: return _unknown(symbol,server,timezone_name,"terminal_session_api_unavailable")
    if not isinstance(symbol,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}",symbol): return _unknown(symbol,server,timezone_name,"invalid_symbol")
    if not isinstance(server,str) or not server.strip(): return _unknown(symbol,server,timezone_name,"account_server_unknown")
    if not isinstance(timezone_name,str) or not timezone_name.strip(): return _unknown(symbol,server,timezone_name,"broker_timezone_unknown")
    try:
        ZoneInfo(timezone_name)
        lines=(Path(directory)/f"{symbol}.tsv").read_bytes().decode("utf-8").splitlines()
        if len(lines)<2 or sum(map(len,lines))>32768: return _unknown(symbol,server,timezone_name,"invalid_snapshot")
        version,origin,exported_symbol,stamp,count=lines[0].split("\t"); rows=lines[1:]
        if version!="v1" or origin!=server or exported_symbol!=symbol or int(count)!=len(rows) or not 0<len(rows)<=441: return _unknown(symbol,server,timezone_name,"invalid_snapshot")
        if not -5 <= time.time()-int(stamp) <= 180: return _unknown(symbol,server,timezone_name,"expired_snapshot")
        sessions=[]
        for row in rows:
            day,start,end=map(int,row.split("\t"))
            if not 0<=day<=6 or not 0<=start<86400 or not 0<=end<=172800 or end==start or end-start>86400: return _unknown(symbol,server,timezone_name,"invalid_snapshot")
            weekday=(day+6)%7
            if end<start: end+=86400
            sessions.append({"weekday":weekday,"start":start,"end":min(end,86400)})
            if end>86400: sessions.append({"weekday":(weekday+1)%7,"start":0,"end":end-86400})
    except (OSError,UnicodeError,ValueError,TypeError,ZoneInfoNotFoundError,IndexError):
        return _unknown(symbol,server,timezone_name,"unavailable_snapshot")
    revision=hashlib.sha256("\n".join([origin,exported_symbol,timezone_name,*rows]).encode()).hexdigest()
    return {"state":"known","symbol":symbol,"server":server,"timezone":timezone_name,"sessions":sessions,
            "source":"mt5:mql5-session","revision":revision,"reason":"validated_terminal_export"}

__all__=["read_terminal_quote_schedule"]
