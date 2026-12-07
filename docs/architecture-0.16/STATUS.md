# Stan implementacji 0.16

Gałąź lokalna `codex/storage-baseline-0.16.0` została wznowiona z `12f151c8`, dwa commity po `33f7e113`. Origin nie udostępnia ref tej gałęzi.

Aktywna pętla HA przekazuje ramki stanu i komunikaty połączenia do konsumenta FIFO. Domyślne limity wynoszą 2048 rekordów i 16 MiB przechowywanych ramek, łącznie z wykonywanym rekordem. Licznik rekordów ogranicza dodatkowy narzut kopert. Konsument posiada sesję SQLite. REST zachowuje czas odbioru odpowiedzi i czeka na przyjęte ramki przed uzgodnieniem rewizji, z ograniczonym czasem oczekiwania.

Przepełnienie sygnalizuje lukę i wymusza ponowne połączenie oraz REST resync. Po błędzie transportu wysyłka Control do urządzenia jest blokowana do uzgodnienia stanu. Statystyki transportu i ostatnia luka są dostępne w statusie runtime. Opcjonalny kolektor uniwersalny otrzymuje sygnał luki w kolejności względem ramek.

Konsument nadal wykonuje złożony łańcuch obsługi. Luka transportu nie jest jeszcze trwałym dowodem o zasięgu używanym przez wszystkie ścieżki treningu i kwalifikacji. [Bramy](GATES.md) · [Ścieżki zapisu](WRITE_PATHS.md) · [Punkt wznowienia](REMAINING_WORK.md)

Podstawowe podsumowanie silnika czyta liczbę agentów i confidence z opublikowanego indeksu RAM. Indeks jest inicjalizowany przez silnik i odświeżany także bez migawki HA. Licznik przed pierwszym odświeżeniem pokazuje 0.
