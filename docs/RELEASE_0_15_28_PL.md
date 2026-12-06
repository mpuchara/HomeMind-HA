# Adaptive AI 0.15.28 TEST

Trening może wznowić ten sam zakres historii po kolejnych przerwach związanych z WAL, jeżeli kolejne próby trwale zapisują postęp. Pięć kolejnych odroczeń bez postępu wciąż wymaga ręcznego wznowienia. Prywatne operacje kończące przygotowanie kopii mogą trwać przy miękkim progu WAL bazy źródłowej. Nadal obowiązują twarde limity WAL i rezerwa dysku.

Zachowaj istniejący katalog danych dodatku. W instalacji lokalnej podmień źródła, przebuduj i uruchom dodatek. Następnie ponów trzeci trening w trybie użytym wcześniej. Jeżeli źródło, konfiguracja agenta i zapisany opis zadania z 0.15.27 przejdą weryfikację, wznowienie wykorzysta wcześniej przygotowaną kopię.

Test z rzeczywistym plikiem WAL wymusił sześć kolejnych przerw i porównał wynikową kopię z przygotowaniem bez tych przerw. Test przeprowadzono na hoście. Potwierdzenie treningu tego agenta na Raspberry Pi pozostaje otwarte.
