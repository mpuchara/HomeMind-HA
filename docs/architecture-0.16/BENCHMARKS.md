# Benchmarki

Narzędzie porównawcze repozytorium: `tools/benchmark_full_runtime_pair.py`. Do akceptacji porównać te same dane i okna pomiarowe na baseline i kandydacie. Osobno rejestrować latencję ingress/intent/ACK, Correct, tempo logiki replay i bajty zapisu. Brak nowego pomiaru wydajności i stabilności na urządzeniu dla tej zmiany.


Porównanie Windows/Python 3.11 z c69daf32 dla samej iteracji archiwum SQLite. Prywatna baza testowa, ten sam rekord i zakres po obu stronach, 6 naprzemiennych powtórzeń wariantu, porcje po maksymalnie 256 rekordów. Czasy to mediany.

| Zbiór | Przed | Po |
| --- | ---: | ---: |
| 20 000 rekordów, atrybut testowy 25 znaków | 296,4 ms | 96,9 ms |
| 5 000 rekordów, atrybut testowy 2 048 znaków | 91,7 ms | 57,7 ms |

Pomiar obejmuje iterację, bez treningu modelu, współdzielonej historii i urządzenia Raspberry Pi.

Porównanie CausalHomeStatistics na Windowsie, 402 rekordy dwóch encji, 100 zapytań na przebieg, mediana trzech przebiegów na wariant. Identyczność modelu i odpowiedzi sprawdzono w każdej parze.

| Źródło | Budowa | 100 zapytań |
| --- | ---: | ---: |
| Prywatna generacja | 20,46 ms | 67,81 ms |
| Wspólna zamrożona historia | 21,30 ms | 87,20 ms |

Wspólny wariant sprawdza granice encji przy każdej porcji i wykonuje odczyt po kluczu dostępności. Próba dotyczy jednego komponentu, więc nie zamyka celu przepustowości treningu na urządzeniu.

Jedna para dwuczęściowych treningów na Windowsie, 960 wejściowych rekordów archiwum, automatyczna selekcja cech i publikacja do Shadow. Wariant testowy pomija kopiowanie ładunku historycznego w przygotowaniu.

| Wariant | Rekordy historii zapisane w kopii | Przygotowanie | Cały proces potomny |
| --- | ---: | ---: | ---: |
| Domyślne kopiowanie | 960 | 0,172 s | 7,158 s |
| Pominięcie kopii w teście | 0 | 0,125 s | 5,904 s |

Odciski nauczonych modeli były identyczne. To pojedyncza para na małym zbiorze. Model, konfiguracja i doświadczenia nadal używały prywatnej bazy.

Próba domyślnego workera po wdrożeniu shared_verified na Windowsie. Baza źródłowa zawierała 1 000 960 rekordów archiwum. Worker zweryfikował 960 rekordów z wybranego zakresu, zapisał 0 rekordów historii do prywatnej bazy i opublikował Shadow. Przygotowanie trwało 0,203 s, a proces potomny 11,396 s. To pojedynczy pomiar kandydata bez pomiaru porównawczego na Raspberry Pi.

Osobna próba dwuczęściowego treningu na instalacji testowej z 26 konfiguracjami agentów i 245 encjami stanu zakończyła się publikacją Shadow. Podczas pracy źródło otrzymało 5816 zapisów testowych. Worker zweryfikował po pięć checkpointów Home Belief i Adaptive Presence bez ich kopiowania. Trening tego workera trwał 96,22 s na hoście.

Próba publikacji 5002 doświadczeń na Windowsie. Weryfikacja i zapis kolejnych porcji zajęły 539,09 ms, a końcowa transakcja aktywacji 11,83 ms. Odczyt po transakcji potwierdził liczbę doświadczeń i tryb Shadow. To pojedynczy pomiar hosta.

Próba rzeczywistego Resume na Windowsie zachowała 479 istniejących doświadczeń i ich ID. Do głównej tabeli dopisano 119 nowych wierszy. Model i aktywny zestaw doświadczeń sprawdzono po ponownym otwarciu Store.

W porównaniu workera odczytującego odziedziczone doświadczenia ze wspólnej bazy z workerem kopiującym wejście prywatna tabela zawierała 119 zamiast 598 wierszy. Obie próby opublikowały zgodny model i zestaw doświadczeń, zachowując ID poprzednich prób. Wynik dotyczy liczby zapisanych wierszy w tej tabeli.

W kontenerze linuksowym z `tmpfs` o rozmiarze 64 MiB uruchomiono Resume, ponowny start workera i dwa warianty odzyskiwania. Kontener z rzeczywistym montowaniem 12 MiB odmówił rozpoczęcia zadania z kodem `training_tmpfs_capacity`. Te pomiary opisują pojemność montowania i działanie limitu. Pomiar zapisów fizycznych i zużycia pamięci na Raspberry Pi pozostaje otwarty.

Próba kolejki przez HTTP w kontenerze AMD64 objęła 3 agentów, 4 encje i 1920 obserwacji. Wszystkie trzy zadania opublikowały Shadow, a proces po restarcie ponownie odczytał pierwsze dwa modele. Worker trwał od 3,69 do 3,73 s z raportowanym szczytem RSS do 72,92 MiB. Test wykonał 7 zapytań do imitacji Recorder i 0 wywołań Control.

Rozszerzona próba z siedmioma dniami i ponad 2,14 mln obserwacji zakończyła przygotowanie pierwszej generacji w 16,84 s. Raport przygotowania wskazał około 5 MiB scratch przy limicie około 28 MiB. Pierwszy worker rozpoczął chronologiczny replay i osiągnął około 20% postępu. Próbę diagnostyczną zatrzymano na tym etapie ze względu na tempo kolejnych fragmentów. Pozostaje pomiar pełnego siedmiodniowego cyklu i ustalenie kosztu fragmentów replayu na tym zestawie.

Przy luce Recorder przygotowanie i synchronizacja w kontenerze AMD64 sprawdziły 40 988 rekordów i wyznaczyły dwa segmenty. Baza źródłowa miała 53 764 096 bajtów. Prywatna baza zajęła 172 032 bajty przy limicie 29 360 128 bajtów i nie zawierała skopiowanych wierszy historii. Wymuszona kopia tego samego zestawu zakończyła się błędem `sqlite_full`. Osobna, mniejsza próba treningowa potwierdziła zgodność polityki i benchmarku ze ścieżką kopiującą.

W kontenerze AMD64 uszkodzono stronę tabeli historii w bazie o rozmiarze 53 764 096 bajtów. Odczyt zweryfikowanych segmentów zwrócił 40 933 wiersze. Diagnoza wskazała 55 niedostępnych rekordów, a przygotowanie zajęło 188 416 bajtów `tmpfs` przy limicie 29 360 128 bajtów. Kopia tego samego archiwum zakończyła się `sqlite_full`. W odrębnym, mniejszym teście rzeczywisty worker opublikował tę samą politykę i benchmark co ścieżka kopiująca.

## 14 grudnia 2026, Windows, syntetyczny worker z cProfile

480 kroków z automatyczną selekcją i kontekstem. Przed i po wprowadzeniu okna liczba stron pobranych przez CausalHomeStatistics wyniosła 1443 i 14, liczba przetworzonych wierszy zapytań w obu próbach 2409, hash uczenia w obu próbach 2f2d77e8ba2c5b0be4405a1a0f79749b76310193471618dbda9cb33db0f09e23. Connection.execute 18230 i 16801, czas własny 0,649 i 0,317 s. statistics_at 2,894 i 1,601 s łącznie z podwywołaniami. Sleep 4,322 i 2,967 s. Inne obciążenie hosta, pojedyncze przebiegi. Liczniki execute obejmują cały proces, pomijają inne API SQL i pobieranie wierszy.

Oddzielny test tools/profile_shared_replay.py, trzy modele opublikowane i wczytane. Każdy worker wykonał 480 kroków i 1430 razy ponownie użył własnego okna. Pomiar przed optymalizacją sortowania.

| Agent | s | kroki/s z całym procesem | execute / 1000 kroków | RSS szczyt B | odczyt/zapis B |
|---|---:|---:|---:|---:|---:|
| 1 | 9,46 | 50,75 | 33694 | 56930304 | 10450069 / 1882001 |
| 2 | 9,56 | 50,19 | 33677 | 57364480 | 10511010 / 1373067 |
| 3 | 11,67 | 41,12 | 33677 | 57593856 | 10292661 / 1878977 |

Próbkowanie psutil co około 50 ms. I/O procesu nie mierzy fizycznych zapisów na kartę. Brak dowodu przyspieszenia 2× ani ponownego użycia pamięci między agentami.

## 14.12.2026 — pomiary syntetyczne

Pliki w measurements/20261214-*.json zawierają wybrane liczniki i czasy. Testy korzystają z lokalnego stubu Recorder. Metryka HTTP obejmuje 12 odczytów /api/agents podczas trzeciego treningu. Nie jest to pomiar podstawowego statusu ani Event → Intent. Test zawiera restart po dwóch modelach, odczyt Shadow, aktualizację starszego wiersza, ochronę zamrożonej obserwacji i kontrolę usuwania nadmiarowych danych. Nie obejmuje sterowania fizycznym urządzeniem.

| Próba | Konfiguracja | Worker 1 / 2 / 3 [s] | p95 HTTP [ms] |
| --- | --- | --- | --- |
| rich2, Windows | 25 agentów, 240 encji, 2 152 480 wpisów | 1386,734 / 1034,109 / 1035,656 | 25,35 |
| latest, AMD64, kod z etapu 6f5a2760 | 3 agentów, 4 encje, 1920 wpisów | 4,285 / 3,893 / 3,970 | 7,16 |
| amdrates, AMD64, kod z etapu 70d146a9 | 3 agentów, 4 encje, 1920 wpisów | 8,609 / 8,073 / 8,264 | 12,82 |

Próba rich2 wystartowała z etapu 740e45ba. Kolejne procesy mogły wczytać zmieniający się kod. Czas replayu wyniósł 1288,525 / 943,982 / 945,740 s. Z tego SQL poza indeksem RAM pochłonął 654,197 / 456,351 / 452,587 s. Ukończono po 28 porcji, 479/478/478 doświadczeń i 115/113/113 próbek benchmarku. Próby nie stanowią porównania wersji na identycznych danych. W tle działały inne procesy testowe.

W osobnej próbie trzech procesów z 844a0a5c liczba trafień współdzielonej kolumny wynosiła 0/1/1, liczba wierszy wczytanych do indeksu 960/480/480. Pierwszy worker budował wspólną kolumnę, następne pobierały ją z pamięci rodzica. Kolumny celu, walidacja granicy, replay, model i benchmark pozostają indywidualne. Limit wynosi 12 MiB, 16 miejsc po 768 KiB. Zakres obejmuje binary_sensor i device_tracker. Restart rodzica zwalnia pamięć. Brak dowodu dwukrotnego przyspieszenia pełnego treningu.

tools/profile_sparse_replay.py mierzy 100 krótkich okien 32 encji na jednej migawce z 192 000 zdarzeń plus dane bazowe testu. Każda metoda zwróciła te same 9600 wierszy, łącznie z opóźnionymi. Wariant pojedynczy trwał 11,360 s, grupowy 7,380 s, grupowy z indeksem received_ts 2,594 s. Liczniki zapytań trackera wyniosły 6402/102/102 wraz z inicjalizacją. Kolejność była stała, więc wynik może zależeć od rozgrzania cache. Pomiar dotyczy tylko odczytów.

W amdrates uzyskano 85,35 / 95,84 / 90,23 wierszy sterownika replayu na sekundę i około 2998 zapytań dwóch trackerów na 1000 wierszy. To liczniki zapytań danych trackera. Wykluczają walidację granic i pozostałe zapytania runtime. Nie są miarą SQL w Live. Zestawy Windows obejmują 420 zaliczonych testów Candidate/Correct/workflow, 101 zapisów i obserwacji, 145 zaliczonych i 2 pominięte w regresjach WAL/treningu oraz 22 zaliczone testy sesji. Zestawy dotyczą kolejnych etapów i mogą się pokrywać.
