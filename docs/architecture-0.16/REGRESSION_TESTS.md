# Testy regresji

Windows, Python 3.11, 61 zaliczonych przypadków w plikach:
- `tests/test_release_134_state_event_pipeline.py`
- `tests/test_release_117_ha_websocket_id_order.py`
- `tests/test_release_227_ingress_corruption.py`

Regresja rozdziela czas ramki od czasu wykonania i sprawdza jego zachowanie w stanie encji, provenance oraz kolejce archiwum. Testy obejmują też duplikaty, zdarzenia spóźnione i kwarantannę danych po błędzie SQLite.

Dodatkowe przypadki pokrywają kompozycję F23, świeżość stanów, odczyt archiwum podczas commitu i rollbacku, buforowanie podczas kontencji oraz batching REST:
- `tests/test_runtime_composition_f23.py`
- `tests/test_release_225_state_freshness.py`
- `tests/test_release_196_deferred_contention.py`
- `tests/test_poll_batch_01525.py`

Konwersja epoch zaczyna od jawnej strefy UTC, aby lokalny czas historii działał również dla wczesnych znaczników w Windows.

Transport aktywny: `tests/test_state_event_transport.py` sprawdza odbiór przy zablokowanym konsumencie, limit rekordów i bajtów, uzgodnienie starszej odpowiedzi REST z nowszą ramką oraz blokadę wysyłki do HA przy awarii sesji. Zestaw regresji transportu, kompozycji, historii i świeżości: 105 testów i 4 podtesty. Osobny zestaw transportu, Executor i Candidate: 62 testy. Wyniki zestawów częściowo się pokrywają.

Po przeniesieniu podstawowego statusu do indeksu RAM wspólny zestaw transportu, startupu, świeżości, historii, kompozycji, Executor i Candidate zaliczył 169 testów i 4 podtesty. Po zmianie obsługi przejściowej awarii sesji transportu zestaw transportu i własności połączeń SQLite zaliczył 16 testów.

Rozdzielenie manual feedback i ACK: rozszerzony zestaw Windows/Python 3.11 zaliczył 216 testów i 9 podtestów po domknięciu połączeń testowych SQLite i zatrzymaniu writerów kompozycji. Dodatkowy zestaw ze scenariuszem nieuzgodnionej luki zaliczył 58 testów i 5 podtestów. Zestawy częściowo się pokrywają. Aktywny test wstrzymuje zapis ręcznej obserwacji albo enqueue Candidate i weryfikuje przyjęcie następnej ramki, trwałą etykietę oraz kontekst zdarzenia. Osobny test odczytuje diagnostyczny przedział luki po ponownym otwarciu bazy.

Granice subskrypcji, Candidate i aktywny runtime: Windows/Python 3.11, 157 testów i 4 podtesty. Osobne zestawy obejmują leniwą dzierżawę sesji, zgodność SQLite i rollback pary metadanych. Test z focusem na nowe zachowania zaliczył 7 przypadków, w tym zablokowaną persystencję, zwolnienie ręcznej blokady i publikację metadanych po commicie Correct.

Tryb odczytu bazy głównej workera: 6 zaliczonych przypadków, w tym rzeczywisty proces potomny przygotowujący generację z odziedziczonym budżetem produkcyjnym oraz próba niedozwolonego zapisu przez Store.

Granica treningowa w procesie nadrzędnym: 63 testy i 3 podtesty na Windows/Python 3.11 (history_recovery_0156, training_generation_0157, training_wal_0158, release_080). Zestaw obejmuje odmowę odtworzenia granicy przez workera, równoległy zapis Store podczas przypiętego odczytu metadanych, proces potomny pod rzeczywistą kontencją SQLite i wznowienie po przerwaniu po zatwierdzonym prefiksie.

Kolejność przygotowania Rebuild: 64 testy i 3 podtesty Windows/Python 3.11. Regresja sprawdza istniejącą historię kontekstu i pojedynczy causal seed przy pustym oknie urządzenia; kopiowanie historii kontekstu nie rozpoczyna się.

Niezależna rejestracja pasywnego Candidate: 47 testów Windows/Python 3.11 obejmujących transport, Candidate, kontekst i kompozycję. Regresja przytrzymuje blokadę menedżera i obserwuje przekazanie dwóch kolejnych aktualizacji stanu.

Porcjowany replay, tracker i RAM: 79 testów i 2 podtesty Windows/Python 3.11. Regresje obejmują remis znacznika czasu, duży rekord, checkpoint WAL między porcjami, read-only, skok i rewind osi czasu oraz odrzucenie indeksowania encji przy limicie RAM. Zestaw obejmuje rzeczywisty proces potomny i istniejące regresje uszkodzonych indeksów.

Migawka granicy i porcji źródłowej: 66 testów i 3 podtesty Windows/Python 3.11 w zestawach WAL, odzyskiwania, selektywnego kopiowania i rzeczywistego workera. Osobna regresja zmienia zakres bieżącej historii po pobraniu pierwszej strony i sprawdza przerwanie przed odczytem kolejnej strony oraz brak opublikowanej generacji.

Migawki odczytów punktowych i synchronizacja segmentu: 80 testów i 2 podtesty Windows/Python 3.11. Po ujednoliceniu zarządzania migawką dodatkowe 4 przypadki sprawdziły wyścig archiwum/dziennik, mutację prefiksu przed następną porcją i ponowne użycie czasu synchronizacji segmentu.

Projekcja bez zapisu zakresu segmentu: 97 testów i 5 podtestów Windows/Python 3.11. Rzeczywisty worker trenował z luką Recorder i opublikował Shadow bez tabeli recovery_projection. Regresje sprawdzają niezależne granice dwóch połączeń, filtr czasu odbioru historycznych i szybkich obserwacji oraz ukrycie checkpointów bez ich usuwania.

Bezpośredni czytnik zakresu i causal seed: 71 testów i 3 podtesty Windows/Python 3.11 w zestawach WAL, odzyskiwania, selektywnego kopiowania i rzeczywistego workera. Porównanie relacyjne zachowuje identyczne rekordy po dopisaniu wiersza do głównej bazy po granicy. Ukierunkowane regresje sprawdziły też odmowę pustego Rebuild i publikację po luce Recorder.

Bezpośrednie punktowe i ograniczone przyrostowe odczyty trackera: 94 testy i 5 podtestów na Windows/Python 3.11. Ukierunkowane próby objęły zgodność danych po późnym odbiorze i dopisaniu wiersza, odmowę po zmianie prefiksu, rzeczywistą publikację modelu Shadow po odczytach ze wspólnej bazy z wyłączonym indeksem RAM oraz niezależną ścieżkę z luką Recorder.

Bezpośredni sterownik celu i indeks RAM: 98 testów i 3 podtesty Windows/Python 3.11. Porównanie dwóch realnych treningów potwierdziło identyczny hash modelu, wyniki benchmarku, holdout i liczbę rekordów sterownika. Dodatkowe przypadki potwierdziły wznowienie od ostatniego klucza przy błędzie odczytu, odrzucenie zmiany prefiksu i zgodność indeksu RAM po obu stronach dolnej granicy z późnym odbiorem. Rzeczywisty worker raportował użycie wspólnego źródła dla indeksu i zakończył w Shadow.

Pełne okno Home Belief i dziennik trackera: 80 testów i 5 podtestów na Windows/Python 3.11 po zmianie obu ścieżek. Wcześniejszy przebieg po zmianie okna Home Belief obejmował także test zagłodzenia WAL. Regresje porównują prognozę i surowe okno obejmujące ponad 512 rekordów, przewijanie, późny odbiór rekordu sprzed granicy, ponowny odczyt z kopii po uszkodzeniu drugiej porcji i odmowę odczytu zmienionego dziennika. Worker z wyłączonym indeksem RAM potwierdza użycie wspólnego archiwum i dziennika oraz publikację Shadow.

Provenance celu w workerze: 102 testy i 5 podtestów Windows/Python 3.11 w zestawach WAL, procesu treningowego, provenance, odtwarzania historii i Home Belief. Test wspólnego złączenia porównuje wynik z kopią, uwzględnia zdarzenie causal seed i sprawdza zamrożenie przy dopisaniu linku oraz odmowę po zmianie zdarzenia. Rzeczywisty worker publikuje Shadow wraz z licznikiem wykluczonych `own_command`. Kontrola trwałych doświadczeń potwierdza brak wykluczonego rekordu.

Seed kontynuacji, selekcja pamięci długiej i indeks przejść: 144 testy i 8 podtestów na Windows/Python 3.11. Regresje porównują wyniki wspólnego i prywatnego źródła, sprawdzają brak SQL o historię i dziennik w kopii podczas budowy indeksu oraz odrzucenie zmienionej granicy. Dwa testy ukierunkowane potwierdziły też awaryjny odczyt z kopii. Test równoważności wznowienia zamyka trwałe zasoby testowego workera przed usunięciem bazy tymczasowej. Dodatkowe 11 testów potwierdziło kontrakt restartu i kontrolę rewizji historii.

Statystyki przyczynowe i checkpointy kontekstu: 139 testów i 5 podtestów na Windows/Python 3.11 przed końcową optymalizacją porcjowania i podłączeniem liczników zakresu. Regresje porównują globalny porządek odbioru z prywatną kopią dla dwóch encji i ponad 512 rekordów, identyczność statystyk przy rewind i wznowieniu, przejście na kopię od ostatniego klucza oraz błąd po mutacji prefiksu. Osobne przypadki sprawdzają checkpointy przed początkiem historii, ignorowanie nowych wpisów oraz równość liczników na granicach przedziałów.

Po podłączeniu liczników przeszło sześć testów ukierunkowanych, w tym rzeczywisty worker i porównanie wyniku treningu przy wspólnym i prywatnym sterowniku zdarzeń.

Selekcja wielu encji i odcisk wznowienia: 143 testy i 158 podtestów na Windows/Python 3.11. Odczyt wielu encji zachował kolejność przy identycznych znacznikach czasu oraz na granicach porcji i przedziałów. Testy wykluczyły dopisane rekordy, sprawdziły wznowienie z kopii bez duplikatów i odrzucenie zmienionej granicy. Końcowa para testów workerów potwierdziła zgodność automatycznej selekcji i publikację identycznego modelu w dwuczęściowym treningu bez historycznego ładunku w prywatnych tabelach. Porównano też liczby benchmarku i zamrożonej walidacji.

Domyślna walidacja wspólnej historii: 128 testów i 6 podtestów na Windows/Python 3.11. Para rzeczywistych workerów potwierdziła identyczny model, benchmark i holdout przy pełnej kopii oraz bez kopiowania historii. Próby awarii obejmują rzeczywiste uszkodzenie strony SQLite podczas przygotowania, lukę Recorder i wstrzyknięty błąd odczytu po przygotowaniu. Ten ostatni zatrzymał publikację i zachował poprzedni model.

Dodatkowe przypadki potwierdziły trzy kolejne publikacje Shadow na tej samej bazie i odczyt modeli po ponownym otwarciu Store. Testy przerwania procesu i sześciu odroczeń przez WAL potwierdziły wznowienie z kursorów walidacji bez ponownego liczenia zatwierdzonych wierszy.

Po podłączeniu postępu walidacji do nadzorcy przeszło 31 przypadków ukierunkowanych na kolejkę, limit SQLite, kontencję i ponowne próby po WAL. Wariant z archiwum ponad miliona rekordów opublikował Shadow po zweryfikowaniu 960 rekordów z wybranego zakresu i bez kopiowania historii.

Wersjonowana publikacja modeli i doświadczeń: 154 testy i 7 podtestów na Windows/Python 3.11. Testy przerwały drugi zapis porcji i transakcję aktywacji. Po ponownym otwarciu Store widoczny był nadal poprzedni model. Wznowienie wykorzystało zapisane wiersze, a kompletna generacja została aktywowana bez pliku bazy workera i bez modyfikacji tabeli doświadczeń. Osobne regresje sprawdziły nowy Correct po zapisie porcji, drugą publikację i odczyt wyłącznie aktywnej generacji, deduplikację oraz zachowanie ID i sekwencji przy zmianie schematu.

Przyrostowa publikacja Resume: 116 testów i 3 podtesty Windows/Python 3.11, z dodatkowym testem rzeczywistego workera i końcowymi próbami ukierunkowanymi. Dwie kolejne generacje zachowały identyfikatory odziedziczonych doświadczeń i potwierdzenia publikacji. Testy sprawdziły odmowę publikacji po zmianie odziedziczonego rekordu, ochronę przed powtórnym użyciem wygasłego ID i równoważny odczyt po ponownym otwarciu Store.

Regresja współdzielonego Resume porównuje wynik procesu potomnego z wymuszonym kopiowaniem. Sprawdza fizyczne wiersze workera, zgodność nauczonej polityki i aktywnych doświadczeń oraz ponowny odczyt Shadow. Test z otwartą transakcją zapisu źródła sprawdza deduplikację i zapis nowych doświadczeń do prywatnej bazy. Osobno potwierdza blokadę zapisu ze strony workera, odcięcie doświadczenia powyżej granicy modelu i odmowę aktywacji po zmianie odziedziczonego rekordu.

Na Windows/Python 3.11 przeszło 86 testów i 3 podtesty przygotowania, replayu, publikacji i restartu, 39 testów Correct, Candidate, Shadow i retencji oraz osobna selekcja 8 testów Resume, luki Recorder i izolacji odczytu. Zestawy częściowo się pokrywają.

Dla `tmpfs` przeszło 39 testów w linuksowym kontenerze AMD64 i 2 testy w emulowanym kontenerze ARM64. Sprawdzono rzeczywisty replay z przerwaniem i wznowieniem, lukę Recorder, uszkodzone strony kontekstu, utratę pliku po kompletnym zapisie wyniku w rejestrze, oczekiwanie na poprzedniego workera oraz odmowę uruchomienia przy braku montowania lub pojemności. Na Windows przeszło 38 testów, 3 przypadki zależne od `tmpfs` pominięto i wykonano na Linuksie. Osobna próba potwierdziła zachowanie rezerwy dysku dla trwałych plików transportowych.

Test kolejki przez HTTP ujawnił zależność od prywatnego checkpointu Home Belief przy pustej liście czujników obecności. Regresja sprawdza wtedy odczyt zamrożonego checkpointu ze źródła i zakaz odczytu prywatnej tabeli. Po poprawce pełny przebieg przez kolejkę opublikował trzy modele Shadow i sprawdził poprzednie modele po restarcie procesu.

Próby Recorder porównały model i benchmark z wymuszoną kopią, w tym wykluczenie własnego polecenia z treningu. Testy potwierdziły tę samą synchronizację w obu segmentach, wykluczenie późno dostępnych obserwacji, zamrożenie identyfikatorów, ochronę źródła przed zapisem i walidację po zmianie prefiksu. Połączenie luki Recorder z uszkodzoną stroną SQLite uruchomiło izolowane odzyskiwanie. Zestaw kontenerowy AMD64 zakończył 27 testów.

Szersza regresja na Windows objęła 102 zaliczone testy, 3 podtesty i 2 pominięcia zależne od platformy. Ponowny test kolejki HTTP w kontenerze opublikował trzy modele Shadow i odczytał poprzednie modele po restarcie. Dodatkowy test sprawdził zatrzymanie workera przed walidacją ładunku, gdy luki Recorder pokrywały całe żądane okno.

Regresje uszkodzonej strony tabeli porównały wszystkie zaufane segmenty i ich wiersze z odczytem kopii. Sprawdziły wynik workerów i tryb Shadow, wznowienie od zatwierdzonego kursora diagnozy, precyzję granic wykluczonego znacznika czasu oraz przełączenie na izolowane odzyskiwanie po uszkodzeniu indeksu pokrywającego. Limit prób zatrzymał obie ścieżki odzyskiwania z zachowaniem poprzedniego modelu. Zestaw AMD64 objął 31 zaliczonych testów. Kolejka HTTP ponownie opublikowała trzy modele Shadow i odczytała wcześniej zapisane modele po restarcie.
