# Pozostałe prace

1. Dokończyć G01/G02. Rozdzielić przyjęcie stanu i przekazanie ACK od manual feedback i pozostałych konsumentów. Zachować rewizję i identyfikator przyjęcia w przekazanych danych. Następnie zapisywać dokładny przedział luki i podłączyć ocenę kompletności do kwalifikacji, publikacji treningu oraz porównań Candidate. Porównać wolny writer, wolny Candidate i ruch REST/WS na aktywnej kompozycji.
2. Przenieść odczyty konfiguracji, modeli i oczekujących potwierdzeń do stanu RAM publikowanego po commicie. Włączyć test śledzenia SQL dla zwykłej inferencji Live, Shadow i Candidate.
3. Przenieść mutacje do jednego koordynatora, z priorytetami i ochroną przed bezpośrednim zapisem. Rozdzielić commit, publikację RAM i diagnostykę. Sprawdzić rollback, retry, konsumentów Correct/Candidate i Control fail-closed.
4. Zastąpić kopię w `training_jobs/history_generations` przez współdzielone wejście i porcjowany replay. Przenieść rejestrowanie granic do nadrzędnego writera. Porównać dane i wynik replay, a następnie przejść pełny cykl publikacji i restartu.
5. Zdjąć zastąpione ścieżki runtime. Zamknąć macierz funkcjonalną, diagnostykę, fault injection i scenariusze 24/50/100 agentów.
6. Zbudować ARM64/AMD64, zweryfikować czystą instalację i opublikować instalator TEST/RC. STABLE wymaga dodatkowo co najmniej 72 godzin na urządzeniu.
