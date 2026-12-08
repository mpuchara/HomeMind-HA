# Bramy 0.16

| Brama | Status | Stan dowodów |
| --- | --- | --- |
| G01 Asynchroniczny transport WS/REST | IN_PROGRESS | Aktywny odbiór WS i ochrona rewizji REST w testach z zablokowanym konsumentem i opóźnioną ramką. Wolny zapis ręcznej obserwacji i wolne zlecenie Candidate nie zatrzymują następnej zmiany stanu w aktywnym teście. Producent pasywnych zdarzeń Candidate nie czeka na blokadę cyklu życia. Pozostały rozdział pozostałych konsumentów i pełny cykl REST/WS. |
| G02 Ograniczone kolejki i luki | IN_PROGRESS | Testy limitów liczby i bajtów oraz jawnej luki. Przedział znanych pominiętych ramek utrwala się w diagnostyce, zweryfikowanej po ponownym otwarciu bazy. Utrwalone są też obserwowane granice rozłączenia i wznowienia. Candidate odrzuca próbki z nieuzgodnionego stanu i starej epoki. Brakuje powiązania okien trwałych z kwalifikacją i publikacją. |
| G03 RAM State Store | IN_PROGRESS | Podstawowy status silnika korzysta z istniejącego indeksu konfiguracji RAM. Brakuje spójnego stanu modeli, konfiguracji i generacji. |
| G04 Zero SQL podczas inferencji | IN_PROGRESS | Leniwa sesja eliminuje samo otwarcie SQLite w ścieżkach bez SQL. Test aktywnego wejścia process_target. Odczyty i zapisy produkcyjnej inferencji nadal wymagają migracji. |
| G05 Jeden właściciel SQLite | OPEN | |
| G06 Worker bez zapisu bazy głównej | PASS | Ścieżka produkcyjna generacji rejestruje granicę i utrwala metadane w procesie nadrzędnym. Worker odczytuje bazę główną w mode=ro i odmawia odtworzenia granicy. Dowody: rzeczywisty proces potomny, kontencja SQLite, przerwanie i wznowienie, odrzucenie zmienionego prefiksu. |
| G07 Zero dyskowych baz roboczych | IN_PROGRESS | Trzech kolejnych agentów opublikowało Shadow bez kopiowania historycznego ładunku w lokalnym teście. Modele odczytano po ponownym otwarciu Store. Na dysku nadal powstają baza konfiguracji i wyników oraz kopia wykorzystywana do odzyskiwania. |
| G08 Współdzielona historia | IN_PROGRESS | Czysty worker używa wspólnego źródła również do odczytów punktowych i ograniczonych przyrostów poza indeksem RAM. Regresje obejmują parity z kopią, dopisanie, późny odbiór i odrzucenie zmienionego prefiksu. Sterownik pojedynczego celu i budowa indeksu RAM również korzystają z zamrożonego źródła w czystej generacji. Wynik modeli porównano dla sterownika wspólnego i prywatnego. Tracker czyta pełne okno Home Belief i dziennik cech w granicach zamrożonego źródła. Worker czyta też powiązane provenance celu, provenance wybranych ID, seed kontynuacji, wejścia indeksu przejść oraz statystyki przyczynowe i checkpointy kontekstu. Wyklucza własne potwierdzenia z doświadczeń. Selekcja wielu encji i odcisk zakresu wznowienia czytają wspólną historię. Domyślne przygotowanie zdrowej generacji pomija kopię. Test porównał model i wyniki benchmarku z wersją przygotowaną z kopią. |
| G09 Porcjowany replay | IN_PROGRESS | Produkcyjny sterownik replay ma porcje z limitami rekordów i bajtów, zamyka migawkę między porcjami i zachowuje kolejność. Testy obejmują causal seed, late receipts, rewind i awaryjny odczyt poza RAM. Porcje historii, causal seed i provenance są czytane w migawce z walidacją granicy encji. Test modyfikuje aktywny prefiks pomiędzy stronami. Projekcja segmentu po luce jest przechowywana w RAM i przekazywana przez lokalne widoki SQLite. Zdrowy replay czyta wspólne źródło bez kopii. Nadal trwa migracja izolowanego odzyskiwania i walidacja wydajności na urządzeniu. |
| G10 Atomowa aktywacja generacji | IN_PROGRESS | Proces nadrzędny zapisuje doświadczenia w porcjach przed transakcją aktywacji. Model i wskaźnik przełączają się atomowo. Testy obejmują przerwanie porcji, odmowę po nowym Correct i aktywację po restarcie bez pliku workera. Resume współdzieli niezmienione doświadczenia i dopisuje tylko nowe. Pozostałe ścieżki publikacji wymagają przeglądu przed zamknięciem bramy. |
| G11 Correct i Candidate | OPEN | |
| G12 Bezpieczeństwo Control | IN_PROGRESS | Test awarii sesji transportu na granicy wywołania HA. Brakuje pełnych scenariuszy przeciążenia i akceptacji Control. |
| G13 Usunięcie starej architektury | OPEN | |
| G14 Pełne testy automatyczne | IN_PROGRESS | Ukierunkowane regresje Windows/Python 3.11. |
| G15 Czysta instalacja i Recorder | OPEN | |
| G16 ARM64 i AMD64 | OPEN | |
| G17 Instalator TEST/RC | OPEN | |
| G18 Walidacja sprzętowa 72 h | OPEN | |
