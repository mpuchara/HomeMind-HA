# Pozostałe prace

1. Dokończyć transport. Zachować powiązanie stanu, receipt watermark, sygnału disconnect i REST. Dodać ograniczenie kolejki w rekordach i bajtach oraz testy luki i przeciążenia przed odłączeniem wolnych konsumentów od WS.
2. Przenieść mutacje do jednego koordynatora, z priorytetami i ochroną przed bezpośrednim zapisem. Rozdzielić commit, publikację RAM i diagnostykę. Sprawdzić rollback, retry, konsumentów Correct/Candidate i Control fail-closed.
3. Zastąpić kopię w `training_jobs/history_generations` przez współdzielone wejście i porcjowany replay. Przenieść rejestrowanie granic do nadrzędnego writera. Porównać dane i wynik replay, a następnie przejść pełny cykl publikacji i restartu.
4. Zdjąć zastąpione ścieżki runtime. Zamknąć macierz funkcjonalną, diagnostykę, fault injection i scenariusze 24/50/100 agentów.
5. Zbudować ARM64/AMD64, zweryfikować czystą instalację i opublikować instalator TEST/RC. STABLE wymaga dodatkowo co najmniej 72 godzin na urządzeniu.
