# Ścieżki zapisu

| Obszar | Właściciel w aktualnym runtime |
| --- | --- |
| Archiwum stanów | Engine buforuje rekordy i woła Store.archive_batch. Odczyty widzą porcję w trakcie commitu. |
| Provenance i ACK | provenance_runtime wiąże decyzje i identyfikatory zdarzeń. Osobne bufory przekazują dane do Store. |
| Obserwacje i Candidate | observation_contract oraz candidate_shadow_persistence i candidate_shadow_deferred mają niezależne bufory. |
| Correct, Control, workflow | Ścieżki HTTP i wykonawcze korzystają z transakcji Store. Manual feedback podczas obsługi zmiany stanu może czytać konfigurację i model. |
| Trening | training_generation przypina odczyt źródła i rejestruje granice. training_process używa prywatnej generacji pod katalogiem training_jobs. Publikacja następuje w procesie nadrzędnym. |
| Maintenance | wal_checkpoint i storage_retention rejestrują i wykonują operacje SQLite swoimi ścieżkami. |

To mapa punktów wejścia. Przed domknięciem koordynatora trzeba policzyć wszystkie rzeczywiste połączenia i mutacje, także w procesie potomnym, startupie i odzyskiwaniu.

WebSocket przekazuje ramki do `StateEventTransport`. Sesja używana przez złożony łańcuch konsumentów jest własnością jego wątku. To przeniesienie punktu wykonania SQL. Tabela nadal opisuje niezależne mutacje, które trzeba scentralizować.
