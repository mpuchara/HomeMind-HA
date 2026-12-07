# Kontrakty danych

Normalizacja WS odkłada niemutowalny `StateEventTiming` obok stanu HA w wiadomości dispatchera. Pending ACK i identyfikatory provenance nadal powstają w dotychczasowych konsumentach. Znacznik HA jest oddzielony od odbioru ramki i przetworzenia w silniku. Dla braku poprawnego czasu zdarzenia roboczym znacznikiem jest czas odbioru, a kolektor otrzymuje osobno informację o braku deklarowanego czasu.

REST stosuje kontrolę rewizji encji i czasu last_updated przy uzgadnianiu migawki. Wspólny kontrakt koperty, sequence i epoch czekają na migrację transportu.
