# HomeMind-HA 0.16.0 TEST

Kandydat etapu 0 na bazie lokalnej 0.15.28 (ac153d325a2695b286d8a9f4b2dbcefb600c4e78). Punkt odniesienia main to 0.15.27 (9758af0d7b1d55f7a3735253a6540a222c69d62c).

## Pomiar trzeciego treningu na Pi

1. Zachowaj katalog danych dodatku. W instalacji lokalnej podmień źródła dodatku z ZIP, przebuduj i uruchom. Potwierdź wersję 0.16.0.
2. W Diagnostics włącz **Start debug log**. Uruchom trening trzeciego agenta w tym samym trybie i zakresie. Po zakończeniu lub zatrzymaniu pobierz **Download log** oraz zapisz stan z panelu. Wyłącz debugowanie po pomiarze.
3. W eksporcie porównaj wpisy `training_storage_pressure` z `sqlite_wal_checkpoint`. Rosnące liczniki zatwierdzonych wierszy i skończonych zapytań oznaczają postęp kopii. `wal_retry_exhausted` oznacza wyczerpanie limitu zastoju. `wal_wait_timeout` oznacza przekroczony czas oczekiwania na ustąpienie presji. Rozmiar pliku WAL interpretuj razem z liczbą pozostałych ramek checkpointu.
4. Kryterium treningu to zapis i ponowne wczytanie modelu oraz uruchomienie Shadow dla tego agenta. Zapisz czasy, wolne miejsce i pomiar rzeczywistych zapisów na wolumenie, kontrolując wpływ innych dodatków.

Nowe wpisy używają istniejącego, ograniczonego bufora RAM. Wersja może wznowić zgodne zadania z 0.15.28 oraz wyczerpane zadanie z 0.15.27 po sprawdzeniu wersji kontraktu, sumy kontrolnej i konfiguracji. Worker nadal sprawdza zamrożone źródło.

## Punkt wznowienia etapu 0

| Obszar | Bieżące punkty wejścia i trwałość |
| --- | --- |
| HA WebSocket, REST i polling | Kompozycja w `runtime_composition.py`; archiwizacja w `engine.py`; historia i import w `storage.py`. |
| Shadow, Control i dowody | `provenance_runtime.py` obsługuje buforowane wpisy; krytyczny intent i ACK korzystają z trwałej persystencji. |
| Obserwacje i okna | `observation_contract.py` i FeatureJournal zapisują próbki oraz ich kontekst; retencja chroni zależności replay. |
| Trening | `training_process.py` nadzoruje potomka; `training_generation.py` tworzy prywatną kopię z checkpointami; `history_recovery.py` publikuje trwały wynik. |
| Konserwacja | `wal_checkpoint.py` prowadzi checkpointy poza blokadą Store; `storage_retention.py` prowadzi retencję. |

Decyzja architektoniczna etapu 0 to zachowanie SQLite i obecnej kompozycji w kandydacie diagnostycznym. Porównanie całego runtime uruchamia istniejący `tools/benchmark_full_runtime_pair.py` z osobnym checkoutem ac153d32. Do zamknięcia etapu pozostały pełna macierz transakcji i konsumentów, porównanie wskaźników w dopasowanym obciążeniu, kontrola SQLite w obrazach ARM64 i AMD64 oraz pomiar sprzętowy.
