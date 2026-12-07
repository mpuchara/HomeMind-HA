# Stan implementacji 0.16

Gałąź `codex/storage-baseline-0.16.0`. Punkt wejścia `33f7e113`, oparty na `origin/main` z `9758af0d`. Zmianę znaczników czasu identyfikuje commit dodający ten dokument.

Aktywny WebSocket przekazuje jeden rekord czasowy do silnika, obserwacji i provenance. Do archiwum i obserwatora trafia czas odbioru ramki. Silnik zachowuje oddzielny czas przyjęcia do kontekstu. Testy ukierunkowane na kompozycję, WebSocket i awarię archiwum mają 61 zaliczonych przypadków na Windows/Python 3.11.

Dispatcher nadal wywołuje konsumentów synchronicznie. Bramy single-writer, zero SQL podczas inferencji, trening RAM i gotowość instalacyjna 0.16 pozostają otwarte. [Macierz przepływów](WRITE_PATHS.md) · [Punkt wznowienia](REMAINING_WORK.md)
