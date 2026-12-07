# Ścieżki zapisu

| Obszar | Właściciel w aktualnym runtime |
| --- | --- |
| Archiwum stanów | Engine buforuje rekordy i woła Store.archive_batch. Odczyty widzą porcję w trakcie commitu. |
| Provenance i ACK | provenance_runtime wiąże decyzje i identyfikatory zdarzeń. Osobne bufory przekazują dane do Store. |
| Obserwacje i Candidate | observation_contract oraz candidate_shadow_persistence i candidate_shadow_deferred mają niezależne bufory. |
| Correct, Control, workflow | Ścieżki HTTP i wykonawcze korzystają z transakcji Store. Zapis obserwacji manual feedback i zlecenie etykiety są na osobnej kolejce. Przygotowanie może czytać konfigurację i model. Para daty i źródła ręcznej blokady jest atomowa. |
| Trening | Store workera generacji otwiera źródło w SQLite mode=ro. training_generation nadal używa niezależnego surowego połączenia do rejestracji granic i przypięcia spójnego odczytu metadanych. training_process używa prywatnej generacji pod katalogiem training_jobs. Publikacja następuje w procesie nadrzędnym. |
| Maintenance | wal_checkpoint i storage_retention rejestrują i wykonują operacje SQLite swoimi ścieżkami. |

To mapa punktów wejścia. Przed domknięciem koordynatora trzeba policzyć wszystkie rzeczywiste połączenia i mutacje, także w procesie potomnym, startupie i odzyskiwaniu.

WebSocket przekazuje ramki do `StateEventTransport`. Sesja używana przez złożony łańcuch konsumentów jest własnością jego wątku. To przeniesienie punktu wykonania SQL. Tabela nadal opisuje niezależne mutacje, które trzeba scentralizować.
