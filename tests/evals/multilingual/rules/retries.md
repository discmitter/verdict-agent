# Zasada: ponawianie wywołań sieciowych

Każde wywołanie sieciowe ma jawny limit czasu. Ponawiamy najwyżej trzy razy z wykładniczym opóźnieniem i losowym
rozrzutem. Operacje nieidempotentne ponawiamy tylko z kluczem idempotencji.
