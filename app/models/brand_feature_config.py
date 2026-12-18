from sqlalchemy import Column, Integer, JSON, String

from app.core.database import Base
from app.models.base import TimestampMixin


class BrandFeatureConfig(Base, TimestampMixin):
    __tablename__ = "brand_feature_configs"

    id = Column(Integer, primary_key=True, index=True)
    brand_key = Column(String(64), unique=True, index=True, nullable=False)
    features = Column(JSON, nullable=False, default=dict)
    updated_by_email = Column(String(255), nullable=True)
