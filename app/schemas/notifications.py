from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class BroadcastAnnouncementOut(BaseModel):
    id: int
    title: str
    message: str
    level: str
    is_active: bool
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    created_by_email: Optional[str] = None
    button_label: Optional[str] = None
    button_link: Optional[str] = None
    image_url: Optional[str] = None
    is_popup: bool = False
    brand: Optional[str] = "all"

    class Config:
        orm_mode = True


class BroadcastAnnouncementCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    message: str = Field(..., min_length=6, max_length=2000)
    level: str = Field(default="info", min_length=4, max_length=16)
    is_active: bool = True
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    button_label: Optional[str] = Field(default=None, max_length=50)
    button_link: Optional[str] = Field(default=None, max_length=255)
    image_url: Optional[str] = Field(default=None, max_length=500)
    is_popup: bool = False
    brand: Optional[str] = Field(default=None, max_length=32)

class BroadcastAnnouncementUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=2, max_length=120)
    message: Optional[str] = Field(default=None, min_length=6, max_length=2000)
    level: Optional[str] = Field(default=None, min_length=4, max_length=16)
    is_active: Optional[bool] = None
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    button_label: Optional[str] = Field(default=None, max_length=50)
    button_link: Optional[str] = Field(default=None, max_length=255)
    image_url: Optional[str] = Field(default=None, max_length=500)
    is_popup: Optional[bool] = None
    brand: Optional[str] = Field(default=None, max_length=32)

class PushNotificationSend(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    message: str = Field(..., min_length=6, max_length=2000)
    image_url: Optional[str] = Field(default=None, max_length=500)
    target_brand: Optional[str] = Field(default=None, max_length=32)


class PushNotificationHistoryOut(BaseModel):
    id: int
    title: str
    message: str
    image_url: Optional[str] = None
    target_brand: str = "meledata"
    recipients_count: int = 0
    sent_by_email: Optional[str] = None
    created_at: Optional[datetime] = None

    class Config:
        orm_mode = True
