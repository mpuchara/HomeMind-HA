# Stan implementacji 0.16

## Aktualizacja 14.12.2026

Wznowiono z e0ae3683 i zachowano wcześniejsze zmiany. Origin zawiera kolejne etapy na codex/storage-baseline-0.16.0. Nie wydano TEST/RC ani STABLE. Testy są syntetyczne. Produkcja HA i jej Recorder pozostają poza zakresem.

- e3283ed1 obsługuje uszkodzone strony bez pełnej kopii historii. 8fced50e poprawia wymianę statusu Windows.
- 9a93c705, c0173006 i e266d4a7 ograniczają koszt kontekstu, walidacji oraz odczytu indeksu. 844a0a5c dodaje współdzielone kolumny RAM.
- 740e45ba sprawdza integralność przygotowanej generacji. 0a8201ae obsługuje ponowienia raportowania luk.
- e114adcf i 9dabb153 podłączają koordynator do runtime. Pozostają bezpośrednie transakcje.
- 6f5a2760 i 33a69c40 grupują odczyty do 32 encji i korzystają z indeksu czasu odbioru. 784ed558 naprawia identyfikację rodzica w QEMU.

## Wcześniejsze etapy

Gałąź lokalna `codex/storage-baseline-0.16.0` została wznowiona z `12f151c8`, dwa commity po `33f7e113`. To historyczny punkt startu. Gałąź jest już opublikowana w origin.

Aktywna pętla HA przekazuje ramki stanu i komunikaty połączenia do konsumenta FIFO. Domyślne limity wynoszą 2048 rekordów i 16 MiB przechowywanych ramek, łącznie z wykonywanym rekordem. Licznik rekordów ogranicza dodatkowy narzut kopert. Konsument posiada sesję SQLite. REST zachowuje czas odbioru odpowiedzi i czeka na przyjęte ramki przed uzgodnieniem rewizji, z ograniczonym czasem oczekiwania.

Przepełnienie sygnalizuje lukę i wymusza ponowne połączenie oraz REST resync. Po błędzie transportu wysyłka Control do urządzenia jest blokowana do uzgodnienia stanu. Statystyki transportu i ostatnia luka są dostępne w statusie runtime. Opcjonalny kolektor uniwersalny otrzymuje sygnał luki w kolejności względem ramek.

Konsument nadal wykonuje złożony łańcuch obsługi. Luka transportu nie jest jeszcze trwałym dowodem o zasięgu używanym przez wszystkie ścieżki treningu i kwalifikacji. [Bramy](GATES.md) · [Ścieżki zapisu](WRITE_PATHS.md) · [Punkt wznowienia](REMAINING_WORK.md)

Podstawowe podsumowanie silnika czyta liczbę agentów i confidence z opublikowanego indeksu RAM. Indeks jest inicjalizowany przez silnik i odświeżany także bez migawki HA. Licznik przed pierwszym odświeżeniem pokazuje 0.

Trwały zapis ręcznej obserwacji dla agenta przed kwalifikacją oraz zlecenie powiązanej etykiety Candidate odbywają się w osobnym konsumencie FIFO (128 rekordów, 4 MiB). Stan, rewizja, identyfikator provenance, czas odbioru i przygotowany kontekst są ustalone przed przekazaniem pozycji. Runtime publikuje blokadę ręczną w RAM przed zakończeniem zapisu. ACK powiązany z rozpoznanym poleceniem trafia do kolejki provenance przed opcjonalnymi konsumentami. Ścieżka główna nadal wykonuje odczyt konfiguracji i modelu przy przygotowaniu ręcznej obserwacji.

Diagnostyka `ha_event_transport_gap` przechowuje pierwszy i ostatni znany czas odbioru pominiętych pozycji, liczbę pozycji i kanał. Wznowienie odbioru nie odtwarza ramek, których HA nie wysłał podczas rozłączenia. Okna utraty dowodów nadal wymagają podłączenia do kwalifikacji i publikacji.

Gdy uzgodnienie po luce jeszcze trwa, manual feedback zapisuje potwierdzoną zmianę użytkownika bez kontekstowej etykiety Candidate. Regresja aktywnego WebSocket sprawdza również tę ścieżkę.

Konsument zapisuje moment wykrycia rozłączenia potwierdzonej subskrypcji oraz potwierdzenie jej odzyskania. Candidate odrzuca kontekst z nieuzgodnionego stanu i odroczony kontekst ze starszej epoki. Przy zmianie epoki resetuje ciągłość porównania, także gdy podczas rozłączenia nie było prób inferencji. Granice połączenia oznaczają czasy obserwacji transportu; nie potwierdzają odzyskania historii przez Recorder.

Wejście inferencji otwiera sesję SQLite dopiero przy pierwszym zwykłym żądaniu SQL. Test aktywnego wejścia `process_target` potwierdza brak otwierania SQLite dla konsumenta pracującego wyłącznie w RAM. Zwykła inferencja produkcyjna nadal zawiera ścieżki SQL. Ręczna blokada i jej źródło zapisują się w jednej transakcji; starszy odroczony zapis nie przywraca zwolnionej blokady.

Dla zadań korzystających z generacji historii worker otwiera bazę źródłową przez `Store.conn` z natywnym SQLite `mode=ro`, aż do podłączenia generacji. Nadal istnieje osobna surowa ścieżka `BEGIN IMMEDIATE` do rejestrowania granicy treningowej w `training_generation.py`.

Proces nadrzędny rejestruje granicę poprzez `Store.conn`, zapisuje ograniczony zestaw metadanych w dotychczasowym checkpoincie, a następnie uruchamia workera. Przypięty odczyt widzi tę samą wersję metadanych po zwolnieniu writera. Worker weryfikuje zachowany prefiks w trybie read-only i nie odtwarza brakującej lub przestarzałej granicy. Przy zmianie między przygotowaniem a startem nadrzędny supervisor może ponowić przygotowanie jeden raz. Sam zapis metadanych nie jest raportowany jako wznowienie kopiowania historii.

Region `history_generations` nadal zawiera dyskową bazę roboczą z kopią historii. Usunięcie tej kopii i współdzielone wejście treningu pozostają osobnym etapem.

Przygotowanie historii kopiuje najpierw rekordy urządzenia docelowego. W Rebuild brak rekordów w poprawnie odczytanym, zamrożonym oknie zatrzymuje próbę przed kopiowaniem historii kontekstu. Pojedynczy causal seed sprzed okna nie jest dowodem nowej obserwacji. Resume i ścieżka odzyskiwania uszkodzonych danych zachowują dotychczasowe zasady.

Przyjęcie pasywnego zdarzenia Candidate korzysta z osobnej krótkiej blokady kolejki RAM. Test przytrzymuje blokadę cyklu życia Candidate i potwierdza przyjęcie dwóch kolejnych zmian przed jej zwolnieniem oraz późniejsze zapisanie obserwacji Candidate.

Porcjowany replay używa kursora SQLite `(ts,id)` w trybie read-only. Każda porcja ma limit liczby rekordów i 2 MiB szacowanego ładunku w Pythonie. Pojedynczy większy rekord jest zwracany osobno. Migawka SQL jest zamykana przed przekazaniem porcji, co pozwala na checkpoint WAL podczas konsumpcji. Trackery i indeks RAM korzystają z odczytu. Budowa indeksu sprawdza budżet po każdym rekordzie, a aktualizacja causal seed Home Belief wybiera najnowszy przyczynowo dostępny rekord na encję. Raw okno Home Belief pozostaje bez zmian.

Porcje przygotowania generacji walidują granicę encji i czytają rekordy w tej samej krótkiej migawce SQLite. Obejmuje to zwykły odczyt historii, causal seed i metadane obserwacji oraz provenance, wraz z odczytem kluczy i rekordów przy odzyskiwaniu tych metadanych. Pełna walidacja źródła nadal obowiązuje przed akceptacją generacji.

Tracker łączy odczyty SQL archiwum i dziennika cech w jednej migawce dla odczytu as-of, porcji przyrostowej i aktualizacji causal seed. Odczyt przejść z archiwum obejmuje stan początkowy i przedział w jednej migawce. Migawki kończą się przed interpretacją wyników. Regresja wykonuje commit między odczytem archiwum i dziennika oraz sprawdza widoczność dopiero przy następnej operacji.

Przy segmentach po luce worker trzyma w RAM wyliczony wspólny czas synchronizacji i przekazuje go przy aktywacji segmentu. Aktywacja nadal używa dyskowej projekcji, ale pomija ponowny odczyt danych do wyliczenia tego czasu.

Worker przechowuje aktywny segment po luce w RAM. Store i czytniki otwierają lokalne widoki TEMP z granicami czasu zdarzenia i odbioru. Widoki ukrywają checkpointy bieżącego domu i obecności przed replayem segmentu bez usuwania ich z pliku. Między segmentami zamykane są sesje i cache replayu. Nowe generacje nie tworzą tabeli recovery_projection.

Wspólny czytnik archiwum pobiera porcję i pojedynczy causal seed bezpośrednio z zamrożonego źródła, sprawdzając granicę w tej samej migawce SQL. Bieżące przygotowanie prywatnej generacji korzysta z tego czytnika. Rebuild może odrzucić poprawnie odczytane puste okno urządzenia przed kopiowaniem danych replayu. Błąd uszkodzenia SQLite w tym sprawdzeniu pozostawia aktywną ścieżkę odzyskiwania. Późniejsze dopisanie do źródła nie zmienia odczytu zamrożonej porcji, co sprawdza porównanie z dotychczasową kopią.

Dla czystej generacji tracker odczytuje ze wspólnej bazy brakujące w indeksie RAM stany as-of oraz ograniczone przyrosty. Odczyt używa granicy encji, czasu zdarzenia i czasu odbioru. Późny causal seed trafia do replayu dopiero po odbiorze. Zmiana prefiksu zatrzymuje odczyt. Generacje po odzyskiwaniu lub z luką używają wyłącznie izolowanej historii. Prywatna baza wciąż obsługuje pozostałe odczyty i publikację.

Dla jednej encji docelowej w czystej generacji sterownik zdarzeń używa bezpośrednio wspólnego archiwum. Utrzymuje limit bajtów, kolejność i pojedynczy causal seed. Nowe uszkodzenie odczytu może wznowić strumień z wcześniej zweryfikowanej kopii od ostatniego klucza. Zmiana granicy zatrzymuje próbę. Indeks RAM czystej generacji buduje również timeline z porcji wspólnej historii. Osobne zapytania pobierają causal seed, zdarzenia w zakresie oraz spóźnione odbiory. Indeks sprawdza budżet narastająco i zamyka migawkę pomiędzy porcjami.

Tracker czystej generacji odczytuje ze wspólnej historii również pełne okno Home Belief przy braku indeksu RAM. Porcje łączą nowe zdarzenia, późno odebrane rekordy i pojedynczy rekord sprzed dolnej granicy. W razie uszkodzenia SQLite tracker porzuca niekompletny wynik encji i odczytuje całe okno z izolowanej historii. Porcjowanie ogranicza odczyt i czas migawki, a dokładne okno nadal jest przechowywane w pamięci na potrzeby rekonstrukcji.

Tracker Observation Contract odczytuje ze wspólnego źródła także obserwacje as-of, przyrosty i aktualizacje causal seed. Odczyt dziennika respektuje osobną granicę `feature_window`, limit rowid i obie osie czasu. Odczyt surowego okna Home Belief używa historii stanów, a nie dziennika cech. Indeks przejść i pozostałe ścieżki dziennika wymagają przeglądu przed usunięciem prywatnej kopii.

Worker ładuje provenance celu przed uczeniem z odtworzonych okresów. Dla zakresu objętego wspólnym wejściem każda porcja w jednej migawce sprawdza granice historii, powiązań i zdarzeń. Zachowuje metadane zdarzenia powiązanego z causal seed. Rozpoznane `own_command` są uwzględniane w audycie modelu i pomijane przy uczeniu oraz zapisie doświadczeń. Zakresy poza granicą i segmenty odzyskane korzystają z lokalnej generacji.

Czysty worker odczytuje ze wspólnej historii także brakujące w pamięci przejście początkowe przy wznawianiu replayu, jego provenance oraz provenance wybranych próbek pamięci długiej. Skany wyboru tych próbek i liczenia okresów w nowszym zakresie wykorzystują ten sam sterownik co główny replay. Odczyt po ID przepuszcza tylko rekordy okna i pojedynczy zachowany rekord sprzed okna. Budowa indeksu przejść i jego wariantu na fragment używa wspólnego dziennika cech i wspólnej historii na brakach indeksu RAM. Porcje uwzględniają spóźnione odbiory i zachowują dotychczasowe limity przyjęcia encji. Kopia pozostaje dostępna dla danych spoza zakresu, segmentów odzysku i awarii odczytu.

CausalHomeStatistics używa wspólnej historii, gdy zamrożona granica obejmuje wszystkie bezpośrednie źródła obecności. Porcje sortują globalnie po czasie dostępności, czasie zdarzenia i ID. Limit czasu zakresu SQL, maksymalnie 256 rekordów i 2 MiB szacowanego ładunku ograniczają pojedynczy odczyt. Po uszkodzeniu SQLite replay przechodzi na zweryfikowaną kopię od ostatniego klucza. Zmiana granicy zatrzymuje odczyt.

Proces nadrzędny zapisuje dolną granicę checkpointów Home Belief i Adaptive Presence. Worker pobiera checkpoint as-of ze wspólnego źródła, sprawdzając wersję tabeli i limit rowid w tej samej migawce. Starsze zapisane zadania zachowują odczyt z kopii dla zapytań sprzed granicy historii.

Licznik zakresu przy selekcji cech i licznik planowanego replayu używają tej samej granicy. Zapytania liczą po sześciogodzinnych przedziałach i uwzględniają pojedynczy zachowany rekord sprzed okna.

Selekcja cech i ocena kontekstu czytają wiele encji ze wspólnej historii. Każda porcja zachowuje globalną kolejność `(ts,id)` i w swojej migawce sprawdza granice wszystkich encji. Po uszkodzeniu odczytu istniejąca kopia może wznowić strumień po ostatnim kluczu. Wznowienie treningu odczytuje ze wspólnego źródła także liczebność i najwyższą rewizję dokładnego półotwartego okna.

Domyślne przygotowanie zdrowego workera waliduje historię, dziennik cech, provenance i checkpointy kontekstu porcjami bez kopiowania tych danych. Prywatna baza przechowuje metadane, trwałe kursory walidacji, konfigurację, doświadczenia i wynik. Tryb shared_verified blokuje próbę odczytu pustego ładunku z prywatnej bazy i odrzuca wynik, gdy wspólne wejście przestaje być dostępne.

Nowe nadzorowane treningi na Linuksie tworzą bazę przygotowania, replayu i wyników w prywatnym katalogu zweryfikowanego `tmpfs` pod `/dev/shm`. Proces nadrzędny i worker sprawdzają rzeczywiste montowanie. Limit uwzględnia wolne miejsce, pamięć hosta i cgroup, rezerwę 8 MiB oraz miejsce na dziennik SQLite. Brak montowania albo pojemności zatrzymuje zadanie z zachowaniem aktywnego modelu. Po utracie `tmpfs` kompletny wynik w trwałym rejestrze nadal można aktywować. Niedokończony trening można ponowić na podstawie zachowanego archiwum.

Przy znanej luce Recorder i czytelnym SQLite worker odczytuje synchronizowane segmenty ze wspólnego źródła w trybie `mode=ro`. Widoki połączenia ograniczają historię i obserwacje do okna segmentu oraz czasu odbioru. Provenance ma zakres zamrożony podczas przygotowania. Po luce worker czeka na pierwszą dostępną obserwację każdej encji wymaganej do synchronizacji, a kontekst startuje bez checkpointu sprzed luki. Zmiana zamrożonego prefiksu wstrzymuje publikację.

Jeżeli strona tabeli historii jest uszkodzona, a indeks encja–czas jest czytelny, worker diagnozuje brakujący ładunek partiami kluczy i zapisuje znaczniki luk oraz kursory. Dla każdego zaufanego segmentu szuka kluczy w tym indeksie przed odczytem wierszy z tabeli. Granice segmentów są przekazywane jako wartości SQLite, żeby zaokrąglenie literału nie przywracało wykluczonej obserwacji. Awaria indeksu używanego do mapowania lub brak możliwości weryfikacji metadanych przerywa przygotowanie nadzorowanego workera przed kopiowaniem historii (e3283ed1).

Bezpośrednie testy Windows korzystają z lokalnego systemu plików. Fizyczne zapisy związane ze swapem systemowym i limity na Raspberry Pi wymagają pomiaru na urządzeniu.

Proces nadrzędny zapisuje nową generację doświadczeń porcjami do trwałego rejestru. W trakcie zapisu widoczne pozostają model i doświadczenia poprzedniej generacji. Aktywacja przełącza w jednej transakcji wskaźnik doświadczeń, model, wynik walidacji, stan Shadow i powiązany model neuronowy. Correct, odczyty Candidate, deduplikacja oraz wznowienie korzystają z aktywnego zakresu.

Po przerwaniu zapisu proces nadrzędny wznawia po ostatnim zatwierdzonym ID workera. Po zakończonym zapisie może aktywować generację z rejestru także bez pliku bazy workera, jeśli zachował się sprawdzony deskryptor i wynik. Przed aktywacją ponownie sprawdza konfigurację, topologię, granicę wejścia, Correct i poprzednie modele.

Zdrowy worker Resume czyta doświadczenia poprzedniego modelu z bazy głównej otwartej w `mode=ro`. Widok obejmuje zamrożone zakresy źródłowe do ID zapisanego w modelu oraz nowe rekordy z bazy workera. Przed aktywacją proces nadrzędny ponownie sprawdza granicę wejścia i poprzedni model, liczy źródłowe ID porcjami i dopisuje tylko nowe doświadczenia. Zapisane wcześniej ID pozostają widoczne po restarcie. Odzyskiwanie z kopią nadal porównuje jej odziedziczone doświadczenia z bazą główną. Rebuild publikuje niezależny zestaw.

## 14 grudnia 2026

Wznowiono od e0ae3683. e3283ed1 zawiera przerwaną zmianę oraz odmowę kopiowania przy niewiarygodnej projekcji. W G09 jedno okno CausalHomeStatistics obsługuje dwa kursory w procesie. Ponowne użycie zachowuje kontrolę granicy źródła. Indeks RAM pomija sortowanie i rekonstrukcję kolumn już uporządkowanych. Brak potwierdzenia współdzielenia indeksu między procesami.
