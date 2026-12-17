"""Named monitoring locations with stable identities and validated policies."""
from pydantic import BaseModel, ConfigDict, Field, field_validator
from ppe_config import PPEConfig


def location_key(name):
    return name.strip().casefold()


class LocationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=100)
    config: PPEConfig

    @field_validator('name')
    @classmethod
    def clean_name(cls, value):
        value = value.strip()
        if not value or location_key(value) == 'all locations' or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError('Enter a non-empty location name other than All locations, without control characters.')
        return value
