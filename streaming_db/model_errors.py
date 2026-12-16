"""Errors exposed by the model API."""


class InvalidModel(ValueError):
    """A schema, primary key, or record failed validation."""


class SchemaVersionMismatch(ValueError):
    """A stored record declares a different schema version."""


class MissingRecord(KeyError):
    """The primary key is absent from the selected snapshot."""


class UnknownVersion(KeyError):
    """The dataset version is absent from the opened catalog."""


class DuplicatePrimaryKey(ValueError):
    """The primary key already exists in the current snapshot."""


class UnsupportedQuery(NotImplementedError):
    """Only direct primary-key lookups are supported."""


class CorruptMedia(ValueError):
    """The catalog, snapshot, or model payload cannot be read reliably."""


class InvalidKey(ValueError):
    """The encryption key is malformed (it must be 32 bytes)."""


class WrongKey(ValueError):
    """An encrypted record failed authentication: wrong key, or altered data."""


class EncryptedRecord(ValueError):
    """The record's encryption state does not match the key given (or not given)."""
