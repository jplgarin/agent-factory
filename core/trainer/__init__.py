"""The trainer: what it knows of its user and the rules it goes by (docs/TRAINER.md).

Everything in this package is pure. It reads no clock, opens no file and asks no model:
what a model read and what the record holds go in, and what to store and what to say
come out. So every rule in it can be tested, and none of it knows whose trainer it is.
"""
