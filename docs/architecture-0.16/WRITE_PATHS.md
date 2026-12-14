# Ścieżki zapisu

| Obszar | Właściciel w aktualnym runtime |
| --- | --- |
| Archiwum stanów | Engine buforuje rekordy i woła Store.archive_batch. Odczyty widzą porcję w trakcie commitu. |
| Provenance i ACK | provenance_runtime wiąże decyzje i identyfikatory zdarzeń. Osobne bufory przekazują dane do Store. |
| Obserwacje i Candidate | observation_contract oraz candidate_shadow_persistence i candidate_shadow_deferred mają niezależne bufory. |
| Correct, Control, workflow | Ścieżki HTTP i wykonawcze korzystają z transakcji Store. Zapis obserwacji manual feedback i zlecenie etykiety są na osobnej kolejce. Przygotowanie może czytać konfigurację i model. Para daty i źródła ręcznej blokady jest atomowa. |
| Trening | Proces nadrzędny rejestruje granicę przez Store. Nadzorowane zadanie linuksowe zapisuje metadane przygotowania, kursor i wynik replayu w `tmpfs`. Worker otwiera źródło w `mode=ro`. Zdrowa ścieżka, segmenty po luce Recorder i uszkodzenia tabeli historii z czytelnym indeksem encja–czas korzystają z odczytu bez kopii. Deskryptor zadania, wynik JSON i rejestr publikacji pozostają trwałe. |
| Maintenance | wal_checkpoint i storage_retention rejestrują i wykonują operacje SQLite swoimi ścieżkami. |

To mapa punktów wejścia. Przed domknięciem koordynatora trzeba policzyć wszystkie rzeczywiste połączenia i mutacje, także w procesie potomnym, startupie i odzyskiwaniu.

WebSocket przekazuje ramki do `StateEventTransport`. Sesja używana przez złożony łańcuch konsumentów jest własnością jego wątku. To przeniesienie punktu wykonania SQL. Tabela nadal opisuje niezależne mutacje, które trzeba scentralizować.

Pełne okno Home Belief i odczyty dziennika cech trackera używają odrębnych granic historii i obserwacji w głównej bazie, przez połączenie workera w trybie read-only. Ich odczyt nadal ma do dyspozycji uprzednio zweryfikowaną kopię.

Powiązane provenance celu jest czytane w trybie read-only. Worker filtruje własne potwierdzenia przed istniejącą transakcją zapisu doświadczeń. Licznik wykluczeń zapisuje w dotychczasowym audycie modelu.

Wspólny odczyt indeksu przejść i rekordów początkowych workera również używa trybu read-only. Prywatna generacja nadal przechowuje checkpointy, wyniki i dane potrzebne do odzyskiwania.

CausalHomeStatistics korzysta z połączenia read-only na czas fragmentu treningu. Każda porcja kończy migawkę przed przetworzeniem danych. Checkpointy kontekstu są nadal kopiowane dla odczytów awaryjnych. Granica tych checkpointów jest częścią metadanych rejestrowanych przez proces nadrzędny.

Selekcja cech, ocena kontekstu i odcisk zakresu wznowienia czytają główną bazę w trybie read-only. Test z pominięciem ładunku historycznego zachowuje istniejące transakcje prywatnej bazy dla konfiguracji i wyników, w tym publikację przez proces nadrzędny.

W trybie shared_verified worker zapisuje w prywatnej bazie kursory walidacji i wyniki treningu. Przygotowanie czyta ładunek historyczny w trybie read-only i nie zapisuje go w prywatnej bazie. Ścieżka odzyskiwania zapisuje dane według własnych kursorów. Proces nadrzędny nadal zatwierdza publikację modelu.

Proces nadrzędny zapisuje doświadczenia przygotowywanej generacji w transakcjach do 128 rekordów z limitem szacowanego ładunku 2 MiB. Większy pojedynczy rekord ma osobną porcję. Stronę z pliku workera odczytuje przed wejściem pod blokadę zapisu. Transakcja aktywacji zmienia wskaźnik, model, cykl życia i potwierdzenie publikacji. Retencja pomija aktywnie przygotowywane wyniki.

Przy Resume proces nadrzędny zapisuje zakresy odziedziczonych doświadczeń i nowe rekordy. Każdy zakres wskazuje bezpośrednio fizyczną generację źródłową. Zdrowy worker odczytuje te zakresy przez lokalny widok SQLite, z główną bazą podłączoną w `mode=ro`. Prywatne wiersze mają ID powyżej granicy poprzedniego modelu. Odczyt i deduplikacja korzystają z obu części. Publikacja sprawdza granicę mutacji, liczbę widocznych rekordów i najwyższe ID podane przez worker.

Przy samej luce Recorder prywatna generacja przechowuje metadane, kursory walidacji i wynik. Odczyt historii, obserwacji i provenance wykorzystuje widoki `TEMP` nad źródłem `mode=ro`. Synchronizacja pobiera porcje po 512 identyfikatorów i znaczników czasu. Uszkodzona strona tabeli historii z czytelnym indeksem encja–czas korzysta z tej projekcji. Worker zapisuje wtedy mapę luk i kursory diagnozy, a wiersze pobiera po kluczu głównym dopiero po dopasowaniu znacznika czasu w indeksie. Bez wiarygodnej mapy worker przerywa trening przed kopiowaniem archiwum.

Okno odczytu obecności jest lokalne dla obiektu CausalHomeStatistics. Nie zapisuje danych na dysk. Zajmuje najwyżej 1/4 dostępnego po checkpointach budżetu i pomniejsza budżet kursorów. Przy zbyt gęstej grupie odczyt przechodzi przez ten sam strumień. Testowe porównanie kopii pozostaje dostępne poza nadzorowanym workerem.

## Koordynator w runtime 14.12.2026

main uruchamia PersistenceCoordinator. Store.persist przekazuje funkcję transakcji do wątku właściciela i odbiera wynik po zakończeniu transakcji. Dostępne są dwie ograniczone kolejki. Przy wyłączonym koordynatorze działa lokalna ścieżka narzędzi i testów. Zakres e114adcf i 9dabb153 obejmuje m.in. porcje archiwum, zapisy modelu, przygotowanie i aktywację generacji, operacje kolejki workflow, provenance, kontrakt obserwacji i podsumowania Candidate, w tym zablokowany Shadow.

Granice transakcji przekazanej przez wywołującego pozostają wiążące. Bezpośrednie operacje przez conn, w szczególności złożony Correct i zagnieżdżone operacje, nadal wymagają przeniesienia. Nie wolno ponownie pobierać blokady wątku zlecającego wewnątrz callbacku. Zmierzyć oczekiwanie pod blokadą Store oraz opóźnienie priorytetowych operacji podczas nasycenia. Brak globalnej blokady zapisu poza właścicielem.
