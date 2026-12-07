# HomeMind-HA — persystencja na microSD

Stan z 2 grudnia 2026 r. Wersja rozwojowa **0.15.26 TEST** na gałęzi
`codex/storage-redesign-0.15.26`, od wersji 0.15.25
(`f16bc60e15ca0d5f1ca6548d2eafc0cc3173c0dd`,
`origin/codex/poll-batch-0.15.25`). `origin/main` wskazywał wersję 0.14.185.
To pierwszy etap przebudowy. Wydanie produkcyjne wymaga testów porównawczych,
próby na fizycznym Raspberry Pi i zamknięcia luk wymienionych poniżej.
[Draft PR #391](https://github.com/mpuchara/HomeMind-HA/pull/391)

## Baseline produkcyjny

Źródła to lokalny eksport Runtime Debug, log dodatku i odczyt UI przez otwartą
sesję. W repozytorium pozostają tylko zagregowane wyniki. Osobnego pliku z
referencyjnym zrzutem ekranu nie znaleziono. Produkcyjne sprawdzenie objęło
widok agentów, Candidate i Storage Health. Próbę zapisu Correct wykonano
wyłącznie na lokalnych bazach testowych.

| Obszar | Dowód z 0.15.25 |
|---|---|
| Skala | 24 skonfigurowane agenty, 2 Shadow i 0 Control w odczytanej chwili, 780 encji, 248 potencjalnych kontekstowych |
| Baza i I/O | 6,96 GiB bazy, ok. 52,2 GiB wolnego miejsca, poziom budżetu `normal`. 393,6 GiB od początku pomiarów. Około 3,0 GiB/h w eksporcie oraz 3,4 GiB/h w późniejszym odczycie UI. Są to liczniki procesu Linux, które mogą uwzględniać zakończonych potomków. |
| WAL | 43 944 PASSIVE, maks. 21,34 s, 332 próby TRUNCATE i 281 sukcesów. Ostatni pomiar w eksporcie miał 20 831 z 20 831 ramek przeniesionych, a plik WAL nadal zajmował ok. 82,5 MiB. |
| Persystencja | 330 342 luki raw audit w eksporcie i 348 737 w późniejszym odczycie UI, 4 zdarzenia zachowane w RAM. Provenance decisions odnotował 1 009 błędów i 89 864 udane batche obejmujące 371 530 wierszy, średnio ok. 4,1 wiersza na batch. Storage recovery odnotował 1 056 błędów i 44 910 wycinków pracy. |
| Trening | 4 705 272 skopiowane unikalne wiersze, 1,19 GiB scratch, ok. 4,34 GiB w ostatnim skumulowanym liczniku I/O workera i ok. 365 MiB szczytowego RSS. Licznika workera nie sumuje się z licznikiem runtime. |
| Correct | 19 żądań POST `correct-label`, 14 odpowiedzi 200 i 5 odpowiedzi 503. Log HTTP nie zawiera treści odpowiedzi. |
| Kandydat | `candidate_correct` aktywny, ostatni heartbeat sprzed 181,7 s. UI pokazywał aktywny fine-tuning, 100% i brak prób Shadow. |
| Latencja | W odczycie UI p95 event → decision 549 ms, a chwilowy p95 event → intent 371 ms. Brak prób komend HA w tym oknie. |

- Normalna przestrzeń dyskowa i zgłoszone `SQLITE_CORRUPT` współwystępowały.
  Potwierdza to oddzielenie problemu integralności od budżetu miejsca. Brak
  danych z kernela, MMC, systemu plików i zasilania Pi. Przyczyna fizyczna
  pozostaje nieustalona.
- `WALCheckpointWorker._run` w 0.15.25 porównuje zaalokowaną długość WAL
  z progiem. SQLite ponownie używa pliku po checkpoint. Na teście ten warunek
  cyklicznie uruchamiał PASSIVE mimo pełnego przeniesienia poprzedniej porcji.
  Sam licznik wywołań nie mierzy dodatkowych bajtów zapisu.
- Jawna trasa `correct-label` mapuje błędy sklasyfikowane jako busy/locked
  na 503. `Store.correct_label_transaction` czeka do 250 ms na `Store.lock`,
  po czym próbuje `BEGIN IMMEDIATE` z krótkim limitem SQLite. Obie ścieżki
  mogą dać ten sam kod HTTP. Brak danych pozwalających przypisać konkretne
  żądania do jednej z nich albo powiązać je z uszkodzeniem.
- `AgentCandidateManager._worker_loop` aktualizuje heartbeat przed i po całym
  przebiegu konserwacji. Fine-tuning działa wewnątrz tego przebiegu.
  Obserwacja pokazuje starą granicę przebiegu. Rozstrzygnięcie postępu
  wymaga etapowych znaczników workera albo próbkowania stosu na teście.
- Eksport wskazuje SQLite 3.53.4 w runtime. Testowy obraz
  `python:3.13-alpine` użył 3.53.4 z `THREADSAFE=1`, `TEMP_STORE=1`,
  `DEFAULT_WAL_AUTOCHECKPOINT=1000`, `DEFAULT_SYNCHRONOUS=2` i
  `DEFAULT_WAL_SYNCHRONOUS=2`. `training_process` uruchamia podproces
  przez `sys.executable` bez dziedziczenia obiektów połączeń Pythona.
  Opcje kompilacji i wersja procesu potomnego na produkcyjnym Pi
  pozostają do niezależnego pomiaru. Udokumentowana usterka WAL-reset ma
  poprawkę w 3.51.3 i w 3.53.4. [Historia wersji SQLite](https://www.sqlite.org/changes.html)
  · [Tryby checkpoint](https://www.sqlite.org/c3ref/wal_checkpoint_v2.html)
- Dane archiwum w eksporcie miały flagę `stale`. Długość lokalnego
  archiwum i 780 raportowanych encji nie weryfikują kompletności ani
  rzeczywistej retencji HA Recorder. `ha.py` pobiera historię przez API
  HA, a ścieżki importu zapisują ją w bazie dodatku. Dashboard i eksport
  odczytane w tym etapie nie potwierdzają zakresu Recorder per encja.

## Mapa persystencji

Entrypoint to `run.sh → trial_queue_main.py → preference_queue_main.py →
fast_queue_main.py → queue_main.py → main.py`. `runtime_composition.py`
wiąże końcowe handlery, `agent_workflow_actions` rejestruje
`correct-label`, a `manual_feedback_workflow` dostarcza jego aktywną
implementację. `workflow_request_queue` obsługuje osobny POST Apply Correct
i późniejsze tworzenie dziecka. Wiele zapisów przechodzi przez
`Store.conn`, lecz wspólny `Store.lock` jest lokalny dla procesu.
Checkpoint oraz startupowe TRUNCATE używają osobnych połączeń. Główny
proces ma też wątki deferred provenance, feature/window, kontekstu,
retencji, Candidate i kolejki treningowej. `training_process.py`
tworzy podproces, który zależnie od ścieżki zapisuje prywatną generację
lub korzysta z osobnego Store. `training_generation.py` wykonuje także
na głównej bazie krótki `BEGIN IMMEDIATE` jako barierę wersji.

| Grupa | Tabele lub dane i ścieżki | Częstotliwość, rozmiar i odtwarzalność |
|---|---|---|
| Krytyczne | `agents`, `app_meta` dla konfiguracji, `rl_models`, linia generacji, kwalifikacja, claims, transfer Control, `model_backups` | Zmiana konfiguracji, trening, publikacja, promotion. Rozmiar zależy od modelu. Historia HA może pomóc wytrenować nowy model, ale nie odtworzy poprzedniej konfiguracji, tożsamości i kwalifikacji. |
| Krytyczne | `teaching_rl_labels`, `manual_feedback_journal/effects`, kolejka `agent_workflow_requests`, `agent_correct_operations`, `agent_correct_point_receipts` | Na ręczne działanie lub zmianę stanu zadania. Punkt, jego kontekst i efekt użytkownika pozostają związane z konkretną generacją. |
| Krytyczne | Część `provenance_decisions`, `provenance_commands`, `provenance_experiences`, wybrane `feature_windows` i ich referencje, dowody shadow i confidence | Zapis przy decyzji, dyspozycji, ACK, feedback lub próbie kwalifikacyjnej. Recorder nie zastępuje modelu, wyniku ani relacji decyzja–dyspozycja–ACK. |
| Odtwarzalne warunkowo | `entity_history`, pochodne `historical_experiences`, części `feature_observation_events`, checkpointy domu | Recorder może odtworzyć podzbiór dostępnych stanów. Runtime ma własne czasy odbioru, stan sygnału, kolejność i luki, które wymagają lokalnych danych lub jawnego ograniczenia zakresu. |
| Odtwarzalne warunkowo | `training_generation.py`, snapshoty, prywatne pliki SQLite, robocze indeksy | Kopie selektywne na potrzeby treningu, z weryfikacją wersji wejść i wsparciem wznowienia. Obserwacja produkcyjna wyniosła 1,19 GiB scratch dla jednej generacji. |
| Diagnostyczne i pochodne | `events`, raw audit, część niepowiązanych decyzji Shadow, `policy_backend_shadow_events`, krótkie timingi, cache confidence | Od stałych buforów RAM do wysokiej częstotliwości per zdarzenie. Audyt zawiera także pochodzenie wymagane przez historię i Correct. Retencja oddziela wiersze referencjonowane od zbędnych. |
| Pochodne o znaczeniu treningowym | `context_tournament_observed_pool`, `sensor_quality`, checkpointy i bufory kontekstu | Bufory zapisują m.in. zagregowane liczniki, historię zmiany i payload. Przy wsadzie 192 observed-pool w briefie odnotowano ok. 7,4 s. Należy zmierzyć osobno koszt kodowania, oczekiwania na blokadę, SQL i commit. |

Pozostałe surowe połączenia do zinwentaryzowania na poziomie każdej transakcji
obejmują odczyt archiwum i replay (`archive_overview.py`, `history.py`,
`observation_contract.py`, `replay.py`, `training_snapshot.py`),
modyfikację projekcji w pliku generacji (`history_recovery.py`),
odczyty i wznowienie generacji (`training_process.py` i `training_generation.py`),
startup (`home_bootstrap.py` oraz `storage_budget.py`), keeper oraz WAL
worker. `universal_predecision.py` otwiera własną bazę w RAM. Do pełnej
inwentaryzacji należy dołożyć liczbę bajtów i transakcji per właściciel
oraz sprawdzić, które połączenia odczytowe można wymusić jako `mode=ro`.

Główna baza działa w WAL, zwykły Store używa `NORMAL`, a aktualne operacje
dodania/potwierdzenia Correct `FULL` na osobnym połączeniu. Background ma
krótkie timeouty, a pozostali istniejący klienci 30 s lub 60 s w workerze.
Autocheckpoint jest wyłączany przy aktywnym workerze. Retencja WAL to 16 MiB
przy ponownym użyciu, a przy presji utrzymano oddzielny warunek TRUNCATE.
W runtime pool budżet cache jest współdzielony i mmap wyłączony. Zwykłe
połączenia mają cache 16 MiB, `temp_store=MEMORY` i próbują mmap 64 MiB.
Incremental auto-vacuum dotyczy nowych baz. Rutynowa retencja limituje
inkrementalne sprzątanie i preferuje ponowne użycie wolnych stron.
Nie wprowadzono pełnego VACUUM, nowego rozmiaru strony ani zmian timeoutów.
Ścieżka treningowa kończy prywatną generację przez `FULL`, TRUNCATE i
zamknięcie WAL. Zweryfikowany tmpfs z 0.15.23 dotyczy skrzynki statusów
workera. Montowanie `/tmp` i dostępny budżet RAM na fizycznym Pi
pozostają do pomiaru.

## Zrealizowane zmiany i wyniki

- `4a70b9d9` — monitor WAL używa `data_version` i ramki sprawdza przez
  NOOP na SQLite ≥3.51. W starszej wersji rozmiar WAL pozostaje heurystyką
  dla niezbadanej pracy, a potwierdzony czysty WAL nie wymusza powtórki.
  Sprawdzono późniejszy commit z osobnego połączenia i zwolnienie starego
  snapshotu odczytu. 25 testów checkpoint przeszło na SQLite 3.38.4 i 3.53.4.
- `ed2641a3` — transakcja punktu Correct zapisuje etykietę razem z
  idempotentnym potwierdzeniem. Wiąże żądanie z identyfikatorem i numerem
  generacji, ponowna próba odzyskuje zatwierdzony wynik. UI zachowuje
  zaznaczenie i identyfikator żądania w sesji. Rekonstrukcja pozostaje przed
  transakcją, w wątku HTTP. Trening rozpoczyna dotychczasowe osobne żądanie.
- `16c60810` — izolacja procesu runtime po natywnym
  `SQLITE_CORRUPT`/`SQLITE_NOTADB`, blokada kolejnych zapisów przez
  Store i konserwacji, zatrzymanie nowych dyspozycji Control w Executorze,
  typy błędów i okna I/O, mniej powtarzanych DDL w storage recovery.
  Obwód jest w pamięci procesu, wobec ścieżek korzystających z tego Store.
  Pierwszy zapis z procesu potomnego lub surowej ścieżki niezależnej od
  Store wymaga docelowego właściciela zapisów.
- Testy celowane na rzeczywistym pliku SQLite obejmowały blokadę drugiego
  połączenia, `SQLITE_FULL` kontrolowany limitem stron, uszkodzoną stronę
  testowej tabeli, poprawny odczyt zdrowej części, awarię pomiędzy zapisami
  wewnątrz operacji, powtórkę po utracie odpowiedzi, równoległą powtórkę,
  zmianę generacji i `integrity_check`. Konstrukcja punktu w testach
  potwierdzeń jest kontrolowanym fixture; oddzielne testy kontraktu
  weryfikują ścieżkę Candidate i statyczny UI.
- Ostatni test celowany na Windows objął 82 testy Python i rzeczywisty
  widok Correct uruchomiony w symulacji DOM Node. Testy przeszły. Marker
  pojawił się w czasie poniżej 1 ms w symulacji, a 503 zachowało punkt
  i treść następnego żądania.
- Obraz amd64 z `cc7a92b2` wszedł w stan `ready` z pustego katalogu
  i właściwego PID 1 `trial_queue_main.py`, w sieci `none`.
  Izolowana baza miała 84 tabele łącznie z tabelą systemową,
  175 indeksów, 30 triggerów, stronę 4096 B, `auto_vacuum=INCREMENTAL`
  i `quick_check=ok`. To pomiar schematu domyślnych modułów i lokalnej
  inicjalizacji, bez konfiguracji lub bazy produkcyjnej.
- `tools/validate_training_queue_e2e.py` na `cc7a92b2` zakończył
  trening trzech modeli przez realny proces roboczy i HTTP runtime.
  Potwierdził restart oraz zachowanie modeli, z 8 odczytami stubu
  Recorder i 0 wywołań usług. Fixture rozpoczynał od lokalnie
  wypełnionego archiwum, więc pełny ponowny import z Recorder
  po czystej instalacji nadal wymaga testu.
- Uzupełnienie izolacji zachowuje odczyty w jawnej transakcji po
  kwarantannie i wycofuje otwarty zapis przy wykryciu błędu przed
  commit. Idempotentny odczyt zapisanych potwierdzeń Correct
  pozostaje dostępny tam, gdzie SQLite może odczytać odpowiednią tabelę.

### Porównanie harmonogramu WAL

Uruchom `python tools/benchmark_wal_schedule.py --baseline-ref f16bc60e`.
Porównanie korzysta z tych samych 780 syntetycznych wierszy, tej samej
bazy po inicjalizacji, 6,2 s okna bez nowych danych i jednego zewnętrznego
commitu po oknie. Interwały są celowo skrócone, by test był powtarzalny.

| SQLite | PASSIVE w oknie bezczynności przed → po | Identyczna alokacja WAL | Dane po ostatnim checkpoint |
|---|---:|---:|---|
| 3.38.4, Windows | 6 → 0 | 53 592 B | 781 wierszy, `quick_check=ok` |
| 3.53.4, Linux Docker | 6 → 0 | 53 592 B | 781 wierszy, `quick_check=ok` |

Porównanie mierzy wywołania checkpoint dla kontrolowanego fragmentu
obciążenia. Pomiar wymaganych MiB/h, pamięci i p95 na docelowym obciążeniu
pozostaje otwarty.

### Wznowienie prac

- CI dla `a00f63fd` zbudowało obraz, ale dwa testy ingress zakładały
  przyjmowanie nowych wierszy do kolejki archiwum po wykryciu uszkodzenia.
  `edb37e78` sprawdza zamierzone zachowanie kwarantanny. Stan bieżący
  dociera pod zajętą blokadą Store, wiersz nie trafia do kolejki zapisu,
  a rośnie licznik pominięć. Test heartbeat używa upływu czasu od
  bieżącej wartości monotonicznej, dzięki czemu działa przy długim uptime.
- Dla zwykłych obserwacji Shadow proces grupuje małe partie decyzji
  poniżej 32 pozycji, do osiągnięcia wieku 8 s. Jest to próg gotowości
  dla planisty. Blokada zapisu lub przeciążenie mogą wydłużyć zapis.
  Powiązane decyzje, ACK, raw audit, Control, jawne odczyty wymuszające
  zapis oraz końcowy zapis przy zamknięciu zachowują dotychczasowe
  reguły. Opcjonalny kolektor uczący ma bezpośrednie odczyty SQLite,
  dlatego przy jego włączeniu obowiązuje dotychczasowy cykl.
- Porównanie kontrolowanego strumienia 32 decyzji Shadow w ośmiu
  porcjach zarejestrowało `COMMIT` bezpośrednio w SQLite.
  Dotychczasowy harmonogram wykonał 8 transakcji, nowy 2. Wszystkie
  kolumny 32 zapisanych wierszy były identyczne. Osobno sprawdzono
  natychmiastowe wymuszenie zapisu przez odczyt i partię z korektą.
  Powtórzenie na hoście:
  `PYTHONPATH=tests python -m unittest test_release_132_deferred_durability`.
- W dodatkowym pomiarze SQLite 3.53.4 obie próby zaczęły od pustego WAL,
  z otwartym połączeniem podtrzymującym WAL i bez checkpointu podczas
  pomiaru. W tym samym strumieniu liczba ramek spadła z 40 do 16,
  a długość WAL ze 164 832 do 65 952 B. Obie bazy zachowały 32 decyzje
  i przeszły `quick_check`. To pomiar zapisu WAL w izolowanym teście,
  bez szacowania zapisu całego procesu lub zużycia nośnika.
- Obraz ARM64 z `7d6d0688` osiągnął `ready` w QEMU na pustych danych.
  Pełny przebieg CI tego commita wykazał jedną asercję statyczną
  odwołującą się do dawnego literalnego `wait(2.0)`. Test uwzględnia
  teraz dwusekundowy limit oraz wcześniejsze budzenie po terminie.
- Wcześniejszy dopasowany test syntetyczny 24 agentów w kontenerze
  (`cc7a92b2`, dwie pary) dał p95 event → decision 119,7 → 109,9 ms.
  Przedział resamplingu par obejmuje zarówno poprawę, jak i regresję
  (−26,1% do +44,8%). To próba diagnostyczna sprzed zmiany grupowania,
  bez wniosku o latencji Raspberry Pi.
- Jedna kolejna para `f16bc60e` → `8183d9b7` w kontenerze bez sieci
  obejmowała po 70 s, 24 skonfigurowane agenty, 6 aktywnych,
  kandydatów, UI i identyczny strumień 2800 zdarzeń. Obie próby
  zakończyły się bez wywołań usług HA. p95 event → decision wyniósł
  25,15 → 24,41 ms. Licznik procesu Linux wskazał 19,47 → 19,62 GB/h
  na oknach odpowiednio 61,4 i 68,0 s. Ta para nie wykazała spadku
  zapisu całego procesu. Okna próbkowania różnią się, a strumień
  40 zdarzeń/s jest syntetyczny. Wyniku nie można przenieść na microSD.
- Oddzielny przebieg z włączonym śladem SQL objął 720 zdarzeń,
  start i opróżnienie kolejek. Najczęściej w transakcjach występowały
  `candidate_generation_decisions` (409), `agent_candidate_generations`
  (188), `agent_candidates` (179) i `candidate_generation_comparisons`
  (170). Dla porównania `provenance_decisions` wystąpiło 52 razy,
  a `feature_observation_events` 42 razy. Liczniki tabel mogą dotyczyć
  tej samej transakcji. Ślad liczył instrukcje `COMMIT`, więc nie
  przypisuje bajtów zapisu tabelom. Najbliższy punkt pomiarowy to
  opróżnianie kolejki w `candidate_shadow_persistence.py`, zbiorczy
  zapis decyzji w `agent_candidate_shadow_runtime.py` i atomowe
  podsumowania z kursorem w `performance_f22.py`. Pomiar obejmie
  kolejkę, wiek prób oraz zgodność decyzji i kursora po restarcie.
- W jednorazowej próbie na osobnej kopii kodu zwiększono okno
  grupowania zapisu Candidate z 25 do 250 ms. Przy identycznym
  strumieniu 1000 zdarzeń ślad `candidate_generation_decisions`
  spadł z 557 do 147 transakcji, a licznik zapisanych pakietów
  pozostał 1401 w obu próbach. p95 event → decision wzrósł z 26 do
  41 ms w tym przebiegu z włączonym śladem SQL. Zaobserwowano także
  różną liczbę zakończonych obserwacji, więc wynik nie potwierdza
  zgodności dowodów. Zmiana 250 ms pozostała w kopii eksperymentalnej.
- Dla `8183d9b7` pełne suity jednostkowe CI na Pythonie 3.11 i 3.13
  oraz zadanie budowy obrazu zakończyły się powodzeniem. Próby
  rozszerzone i canary mają własne statusy w [przebiegu CI](https://github.com/mpuchara/HomeMind-HA/actions/runs/46785596453).
  Lokalnie zweryfikowano manifest, identyfikator źródła i SHA-256
  pakietu TEST `HomeMind-HA-0.15.26-addon.zip` z `8183d9b7`:
  `6de090c9781becb9437a79b1a8ec5ce645e71c6b365058be5c0a01a157ddaa49`.

## Kontynuacja

### Obserwacja po naprawie Recorder, 3 grudnia 2026

Raport naprawy potwierdził `FINAL_INTEGRITY=ok`, `FINAL_FK=ok` i wykonaną
podmianę. W przekazanym logu dodatku nie wystąpiły nowe `history_http_error`
ani `database disk image is malformed`. Pierwszy agent ukończył trening
z 1250 doświadczeniami i 407 próbkami benchmarku. Drugi został odrzucony
na bramce publikacji modelu. Poprzedni eksport statusu nie rozróżniał
braku zapisanego modelu, braku wierszy doświadczeń i zerowego przyrostu
nowych doświadczeń w sesji.

Drugi worker skopiował 6 768 475 wierszy z 252 encji w 13 427 commitach.
Przygotowanie zajęło 3 h 26 min, cały worker 3 h 36 min. Osobna baza
osiągnęła około 1,63 GiB, a licznik zapisów procesu workera około 4,29 GiB.
W eksporcie licznik runtime wyniósł około 7,7 GiB/h w ostatniej godzinie
i odnotował 2 551 przypadków `SQLITE_BUSY`. Najdłuższy PASSIVE checkpoint
trwał około 102 s. Liczniki mogą uwzględniać zakończonych potomków,
więc nie sumuje się ich z licznikiem workera.

Nowe zmiany pomijają wtórne indeksy retencji w prywatnej generacji.
W odczytanym logu samo zbudowanie `idx_storage_retention_entity_history`
trwało około 277 s. Indeks jest potrzebny bazie runtime i pozostaje
w źródle. Eksport odrzuconego treningu pokazuje osobno zapis modelu,
liczbę doświadczeń w bazie i w replay oraz próbki benchmarku. Kolejka
raportuje odrzucenie publikacji i zwalnia slot bez automatycznego retry
identyfikowanego jako presja zapisu. Kryteria publikacji są bez zmian.

Przed ponowną wielogodzinną próbą zmierz koszt kopii przy użyciu
selektywnej generacji i sprawdź na rzeczywistym workerze, czy można
wcześniej ocenić dostępność etykiet urządzenia docelowego bez
odrzucania istotnych źródeł doświadczeń. Ogólny cel write rate,
wydajność rzeczywistej instalacji i wynik drugiego agenta pozostają
otwarte.

### Kolejne kroki

1. Sprawdź HEAD gałęzi i aktualne wyniki CI oraz dalsze wpisy w tym pliku.
   Porównaj `f16bc60e` i testową gałąź na tym samym strumieniu wejść.
   Zacznij od identyfikacji liczby commitów, bajtów logicznych i wieku
   batchy dla `provenance`, feature journal, observed pool, retencji i
   statusów treningu. Znaleziona średnia 4,1 wiersza/commit w provenance
   uzasadnia sprawdzenie na dłuższym strumieniu i pomiar rzeczywistych
   zapisów po wdrożeniu grupowania. Wymuś
   równoważność identyfikatorów, event/received time, decyzji, ACK,
   provenance i śladu reward.
2. Przenieś zapisy głównej bazy do jednego logicznego właściciela. Wykorzystaj
   obecne bufory i wspólną bramkę, utrzymując granice atomowości i kolejność
   publikacji do RAM po commit. Odseparuj prywatne pliki treningu. Zmierz
   priorytet Correct, starvation innych kolejek i współbieżność z długim
   odczytem. Ogranicz pamięć i maksymalny koszt transakcji. Rozszerz
   kwarantannę na procesy i startup oraz utrzymaj dostępność UI.
3. Zmierz faktyczny zakres Recorder dla urządzenia i reprezentatywnego
   zestawu sensorów z wartościami atrybutów. Zbuduj współdzieloną warstwę
   wejściową treningu z zachowaniem wersji i causal seed. Zlikwiduj
   duplikację scratch tylko tam, gdzie test parytetu pokrywa dane z
   opóźnionymi zdarzeniami, lukami Recorder i przerwaniem pracy.
4. Podziel Correct na trwały, idempotentny zapis intencji z tożsamością
   punktu i asynchroniczne przygotowanie. Testuj weryfikację generacji
   podczas żądania i przygotowania oraz publikację prawdziwego modelu
   dziecka przez pełną ścieżkę workflow. Dodaj etapowe heartbeat.
5. Zmierz na osobnej instalacji HA na fizycznym Pi z microSD. Porównaj dwa
   obrazy na kopiach tego samego testowego okna Recorder, używając 24
   agentów, 780 encji, tego samego rozkładu stanów i burstów radarowych.
   Rozgrzej cache i obserwuj po minimum 24 h dla normalnego runtime,
   równoległego Correct i treningu. Zapisuj z pomiaru odczyty
   `/proc/*/io`, opóźnienia, cgroups, swap, rodzaj montowania scratch,
   błędy MMC/I/O, ewentualne undervoltage oraz retencję Recorder.
   Wykonaj odcięcie procesu, restart, zapełnienie, błąd I/O i fault
   injection wyłącznie na lokalnej/testowej kopii. Przed i po teście
   wykonaj `integrity_check` offline oraz zweryfikuj brak niedozwolonych
   usług HA.

Warunki wydania obejmują 80–90% mniej zapisów względem dopasowanego
baseline, runtime poniżej 100 MiB/h (preferowane <50), niższy koszt
treningu, p95 zapisu Correct <1 s, reakcję UI <200 ms, preferowane
p95 event → intent <300 ms i <500 ms podczas treningu, zero utraconych
zaakceptowanych korekt i duplikatów po retry, brak nieobsłużonych błędów
BUSY/LOCKED, ograniczony RAM, integralność po restartach oraz brak
negatywnego wpływu na HA. Czystą instalację weryfikuj z osobnym, pustym
katalogiem danych dodatku i zachowaną historią HA Recorder. Wydanie
instalacyjne następuje po zamknięciu tych warunków.

### Trzeci trening na 0.15.27, 6 grudnia 2026

Panel pokazał pięć startów przygotowania izolowanej historii i zatrzymanie z powodu wyczerpania odroczeń WAL. Replay pozostał na 0%. Załączony log zawiera odpowiedzi HTTP panelu. Brakuje w nim danych pozwalających przypisać wzrost WAL do określonego writera lub czytelnika.

0.15.28 TEST zeruje licznik zastoju po postępie w trwale zapisanej kopii, zachowuje limit pięciu odroczeń bez postępu i odróżnia presję podczas odczytu źródła od prywatnej finalizacji. Test z własną bazą SQLite wymusił sześć przerw i potwierdził identyczność wierszy oraz integralność gotowej kopii. Nadal potrzebna jest weryfikacja na trzecim agencie i pomiar tempa zapisu podczas tej próby.

### 0.16.0 TEST

Punkt wznowienia, zakres pomiaru i instrukcja dla trzeciego treningu są w [notach 0.16.0 TEST](RELEASE_0_16_0_PL.md). Przed kolejnym etapem domknąć macierz persystencji, porównanie runtime i akceptację na Pi.

### Dalsza przebudowa po pomiarze 0.16.0 na Pi

Eksport z 7 grudnia 2026 potwierdza uruchomienie 0.16.0 i SQLite 3.53.4. Pełny trening trzeciego agenta zakończył proces potomny kodem 2 w `Preparation.read_initial_metadata`: `Initial controller/context snapshot exceeded bounded admission time`. Replay nie ruszył. Stan 100% w kolejce opisuje zwolnienie zadania, a nie zapis modelu. Po próbie plik WAL miał 72 573 832 B przy limicie 389 192 731 B; ten pomiar nie określa presji w chwili awarii.

W trybie WAL worker przypina spójną migawkę odczytu, gdy transakcja rejestracji granic nadal posiada slot zapisu. Następnie zatwierdza granice i odczytuje konfigurację, kontekst oraz odciski modeli w oddzielnej sesji read-only. Obie transakcje widzą te same dane wejściowe w momencie przejęcia migawki. Zamknięcie sesji przed kopiowaniem ogranicza czas życia czytelnika. Zgodność potwierdza test równoległego zapisu kontekstu: zapis kończy się podczas odczytu metadanych, a kopia zawiera wcześniejszą wartość. Limit odczytu i kontrola publikacji nadal obowiązują. Weryfikacja końca pełnego treningu na Pi pozostaje otwarta.

#### Właściciele przepływu do migracji

| Obszar | Aktualne wejście i zasób | Kolejny krok |
| --- | --- | --- |
| Strumień HA i synchronizacja REST | `ha.py` i `Engine.on_state_changed` / `Engine.refresh_states` aktualizują `state_map`, rewizje, kontekst i historię. | Jeden kontrakt zdarzeń zachowujący czas zdarzenia i odbioru, rewizje REST i kolejność skutków. |
| Archiwum żywe | `Engine._queue_archive_state` i `flush_archive` zbierają porcje; `Store.archive_batch` zapisuje SQLite. Odczyty uwzględniają porcję w trakcie commitu. | Przenieść zachowanie kolejki i nakładkę odczytu, zachowując widoczność podczas commit i retry. |
| Dowody i okna | `provenance_runtime.py`, `observation_contract.py`, `candidate_shadow_persistence.py` i `candidate_shadow_deferred.py` mają osobne porcje. | Przenieść kolejno do wspólnego właściciela zapisu z osobnymi zasadami retencji i priorytetu. |
| Kontrola, Correct, Candidate | `manual_feedback_*.py`, `candidate_http_routes.py`, metody Store oraz potwierdzenie HA. | Zachować trwały intent przed dispatch i sprawdzić atomową aktywację modelu oraz korekt. |
| Trening i replay | `training_queue.py`, `training_process.py`, `training_generation.py`, `training_snapshot.py`, `history_recovery.py`, `replay.py`. | Przenieść rejestrację granic do nadrzędnego writera, zachować migawkę odczytu i zastąpić prywatną kopię dyskową z zachowaniem replay. |
| Konserwacja i odzyskiwanie | `wal_checkpoint.py`, `storage_retention.py`, `storage_budget.py` i `storage_recovery.py`. | Oddzielić read-only diagnostykę i operacje utrzymania koordynować z właścicielem zapisu. |

Następny punkt wejścia to ujednolicenie WS/REST przy istniejącej ścieżce efektów ubocznych. Następnie pozostają migracja konsumentów, koordynator zapisów, pełny trening RAM i aktywacja generacji. Porównanie całego runtime z etapu 0 było krótkim testem syntetycznym; pomiar wolumenu i pełna macierz transakcji pozostają otwarte.

#### Założenie wdrożenia

Użytkownik wybrał czystą instalację nowego dodatku. Docelowy format bazy i modeli można zdefiniować od początku. Ścieżki migracji i obsługa dawnych wersji nie są warunkami wydania nowej architektury. Weryfikacja obejmuje start z pustych danych dodatku, z dostępem do HA Recorder jako źródła historii. Wcześniejsze instalacje i ich dane pozostają poza zakresem operacji.

Pierwsza zmiana ingress łączy rejestrowanie rewizji, czasu odbioru i obserwacji kontekstu dla WS i REST w Engine. WS zachowuje czas odebrania ramki, a REST czas ukończenia odczytu. Warunki deduplikacji, odrzucania starszych zmian i kolejność wywołań warstw wymagających danych z dotychczasowego routingu są zachowane. Testy ukierunkowane obejmują resync i dostępność ingress podczas kwarantanny bazy. Kolejny krok to zastąpienie zagnieżdżonych wrapperów jednym przekazaniem zaakceptowanej zmiany do konsumentów i usunięcie synchronicznego odczytu/zapisu z normalnego wejścia WS.

#### Wspólne wejście WebSocket

`state_event_pipeline.py` utrzymuje stały punkt wejścia WebSocket. Każdy z czterech konsumentów dostaje dalszy handler bezpośrednio od kompozycji runtime, a końcowa asercja sprawdza kolejność i wykrywa obce nadpisanie. Stan zaakceptowany przez Engine jest sygnalizowany konsumentom jawnie. Duplikaty i starsze stany nie uruchamiają dodatkowego uczenia z ręcznych zmian, obserwacji Candidate ani nadpisania czasu próbki. Provenance nadal może rejestrować przyjęcie zdarzenia do audytu i obsługiwać potwierdzenia wykonania zgodnie z istniejącym kontraktem. To nadal transport synchroniczny w ramach jednego wywołania. Następny krok to ograniczone kolejki i rozdzielenie zapisów ręcznego uczenia od wejścia WS. REST nadal wchodzi przez istniejącą ścieżkę uzgadniania migawki.

Aktualny punkt wznowienia i kontrakty są opisane w [dokumentacji przebudowy 0.16](architecture-0.16/STATUS.md).
