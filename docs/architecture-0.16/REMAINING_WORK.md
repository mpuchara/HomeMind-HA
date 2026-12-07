# Pozostałe prace

1. Dokończyć G01/G02. Powiązać zapisane granice połączenia i luki transportu z konkretnymi zakresami dowodu. Candidate odrzuca już bieżące próbki o nieuzgodnionej lub przestarzałej epoce. Sprawdzać przecięcie z oknem danych dla kwalifikacji, publikacji treningu oraz porównań Candidate i potwierdzać ponownie dopiero po wiarygodnym uzupełnieniu danych. Utrwalony diagnostycznie przedział znanych pominiętych ramek nie obejmuje ramek niewidzianych w czasie rozłączenia. Następnie odseparować pozostałe obserwacje, archiwum i koszt przygotowania ręcznej obserwacji od aktualizacji stanu.
2. Przenieść odczyty konfiguracji, modeli i oczekujących potwierdzeń do stanu RAM publikowanego po commicie. Włączyć test śledzenia SQL dla zwykłej inferencji Live, Shadow i Candidate.
3. Przenieść mutacje do jednego koordynatora, z priorytetami i ochroną przed bezpośrednim zapisem. Rozdzielić commit, publikację RAM i diagnostykę. Sprawdzić rollback, retry, konsumentów Correct/Candidate i Control fail-closed.
4. Zastąpić kopię w `training_jobs/history_generations` przez współdzielone wejście i porcjowany replay. Przenieść rejestrowanie granic do nadrzędnego writera. Porównać dane i wynik replay, a następnie przejść pełny cykl publikacji i restartu.
5. Zdjąć zastąpione ścieżki runtime. Zamknąć macierz funkcjonalną, diagnostykę, fault injection i scenariusze 24/50/100 agentów.
6. Zbudować ARM64/AMD64, zweryfikować czystą instalację i opublikować instalator TEST/RC. STABLE wymaga dodatkowo co najmniej 72 godzin na urządzeniu.
