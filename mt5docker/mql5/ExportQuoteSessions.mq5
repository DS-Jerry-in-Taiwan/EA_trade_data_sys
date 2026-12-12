// Read-only chart expert. Exports weekly quote sessions for selected symbols.
// Files are local to this terminal's MQL5/Files/QuoteSessions directory.
#property strict

bool SafeSymbol(const string symbol)
{
   if(StringLen(symbol)==0 || StringLen(symbol)>64 || StringFind(symbol,"..")>=0)
      return false;
   for(int i=0;i<StringLen(symbol);i++)
   {
      ushort c=StringGetCharacter(symbol,i);
      if(!((c>='A' && c<='Z') || (c>='a' && c<='z') ||
           (c>='0' && c<='9') || c=='.' || c=='_' || c=='-'))
         return false;
   }
   return true;
}

void ExportSymbol(const string symbol, const string server)
{
   if(!SafeSymbol(symbol) || !SymbolIsSynchronized(symbol)) return;
   string rows="";
   int count=0;
   for(int day=0;day<7;day++)
   {
      for(uint i=0;i<64;i++)
      {
         datetime start=0,end=0;
         ResetLastError();
         if(!SymbolInfoSessionQuote(symbol,(ENUM_DAY_OF_WEEK)day,i,start,end))
         {
            // Exhausting the session indexes returns false with error 4307
            // (observed on Exness build 6230, 2026-12-10). Any other terminal
            // error must stop the export instead of publishing a partial schedule.
            int err=GetLastError();
            if(err!=0 && err!=4307) return;
            break;
         }
         if(i==63) return;
         rows+=StringFormat("%d\t%d\t%d\n",day,(int)start,(int)end);
         count++;
      }
   }
   if(count==0 || !TerminalInfoInteger(TERMINAL_CONNECTED) ||
      AccountInfoString(ACCOUNT_SERVER)!=server) return;
   string path="QuoteSessions\\"+symbol+".tsv";
   string tmp=path+".tmp";
   int handle=FileOpen(tmp,FILE_WRITE|FILE_TXT|FILE_ANSI,0,CP_UTF8);
   if(handle==INVALID_HANDLE) return;
   string header=StringFormat("v1\t%s\t%s\t%I64d\t%d\n",server,symbol,(long)TimeGMT(),count);
   bool written=FileWriteString(handle,header+rows)>0;
   FileClose(handle);
   if(written) FileMove(tmp,0,path,FILE_REWRITE);
}

void OnTimer()
{
   if(!TerminalInfoInteger(TERMINAL_CONNECTED)) return;
   string server=AccountInfoString(ACCOUNT_SERVER);
   if(server=="") return;
   for(int i=0;i<SymbolsTotal(true);i++)
      ExportSymbol(SymbolName(i,true),server);
}

int OnInit()
{
   FolderCreate("QuoteSessions");
   if(!EventSetTimer(60)) return INIT_FAILED;
   OnTimer();
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason) { EventKillTimer(); }
