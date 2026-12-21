# grazr — product

## What this is

A herdr plugin that swaps between a person's Claude accounts so a session keeps working when one account's session or weekly limit runs low. (source: README.md)

## Who it's for

Sendient operators running several Claude subscriptions under herdr.

## Current scope boundaries

- In: rotation by threshold, expiring-sooner handover, manual swap, enrolment.
- Out: anything beyond choosing which enrolled login is active. Changes are not sent upstream unless MJ decides.
