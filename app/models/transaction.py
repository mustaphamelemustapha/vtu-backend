import enum
from sqlalchemy import Column, Integer, String, ForeignKey, Numeric, Index
from sqlalchemy.orm import relationship
from app.core.database import Base, SafeSQLEnum
from app.models.base import TimestampMixin


class TransactionStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    REFUNDED = "refunded"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            val_lower = value.strip().lower()
            for member in cls:
                if member.value.lower() == val_lower or member.name.lower() == val_lower:
                    return member
        return cls.PENDING


class TransactionType(str, enum.Enum):
    DATA = "data"
    WALLET_FUND = "wallet_fund"
    WALLET_TRANSFER = "wallet_transfer"
    AIRTIME = "airtime"
    CABLE = "cable"
    ELECTRICITY = "electricity"
    EXAM = "exam"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            val_lower = value.strip().lower()
            for member in cls:
                if member.value.lower() == val_lower or member.name.lower() == val_lower:
                    return member
        return cls.DATA


class Transaction(Base, TimestampMixin):
    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    reference = Column(String(64), unique=True, nullable=False, index=True)
    network = Column(String(32), nullable=True)
    recipient_phone = Column(String(32), nullable=True)
    data_plan_code = Column(String(64), nullable=True)
    amount = Column(Numeric(12, 2), nullable=False)
    cost_price = Column(Numeric(12, 2), nullable=True)
    status = Column(
        SafeSQLEnum(
            TransactionStatus,
            name="transactionstatus",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=TransactionStatus.PENDING,
    )
    tx_type = Column(
        SafeSQLEnum(
            TransactionType,
            name="transactiontype",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    external_reference = Column(String(64), nullable=True)
    provider = Column(String(64), nullable=True, index=True)
    provider_plan_id = Column(String(64), nullable=True, index=True)
    failure_reason = Column(String(255), nullable=True)

    user = relationship("User", back_populates="transactions")


Index("ix_transactions_user_status", Transaction.user_id, Transaction.status)
Index("ix_transactions_type_status", Transaction.tx_type, Transaction.status)
Index("ix_transactions_created_at", Transaction.created_at)

