# Working with the database

## Queries

Use parameterised queries only. Long-running reports go to the read replica, never to the primary. Every
new query on a large table needs an index review.

## Connections and transactions

Open a connection late and release it early: hold it only for the duration of one unit of work. Keep
transactions short; never wait for a user or a remote call while a transaction is open. Connection limits
of the database are shared by every service that uses it.

## Migrations

Schema changes are backward compatible: add first, migrate data, remove in a later release. Every migration
is reviewed by the owning team.
