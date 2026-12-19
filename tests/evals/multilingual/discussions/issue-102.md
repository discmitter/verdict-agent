# Zgłoszenie 102: eksport danych dla działu finansów

## Format pliku

Dział finansów poprosił o eksport w formacie CSV z separatorem średnika. Zespół dodał nagłówki kolumn i
kodowanie UTF-8 z BOM, żeby arkusz kalkulacyjny poprawnie pokazywał polskie znaki.

## Harmonogram

Eksport uruchamia się co noc. Po dyskusji przesunięto go na godzinę o mniejszym obciążeniu bazy.

## Monitoring

Dodano alert, gdy eksport nie zakończy się w ciągu godziny, oraz panel z czasem trwania kolejnych uruchomień.
