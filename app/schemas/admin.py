from pydantic import BaseModel
from decimal import Decimal
from datetime import datetime
from typing import Optional, List

from app.models.transaction import TransactionStatus, TransactionType
from app.models.user import UserRole


class FundUserWalletRequest(BaseModel):
    user_id: int
    amount: Decimal
    description: str = "Admin funding"


class PricingRuleUpdate(BaseModel):
    network: Optional[str] = None
    tx_type: Optional[str] = None
    provider: Optional[str] = None
    role: str = "user"
    margin: Decimal
    margin_type: Optional[str] = "fixed"  # 'fixed' or 'percentage'


class PricingRuleOut(BaseModel):
    id: int
    network: str
    tx_type: str
    provider: Optional[str] = None
    role: str
    margin: Decimal
    margin_type: str = "fixed"
    kind: str
    class Config:
        orm_mode = True


class PricingRulesResponse(BaseModel):
    items: list[PricingRuleOut]


class AdminTransactionOut(BaseModel):
    id: int
    created_at: datetime
    user_id: int
    user_email: str
    reference: str
    tx_type: TransactionType
    amount: Decimal
    status: TransactionStatus
    network: Optional[str] = None
    data_plan_code: Optional[str] = None
    external_reference: Optional[str] = None
    failure_reason: Optional[str] = None
    class Config:
        orm_mode = True


class AdminTransactionsResponse(BaseModel):
    items: list[AdminTransactionOut]
    total: int
    page: int
    page_size: int


class AdminUserOut(BaseModel):
    id: int
    created_at: Optional[datetime] = None
    email: Optional[str] = ""
    phone_number: Optional[str] = None
    full_name: Optional[str] = ""
    role: Optional[str] = "customer"
    is_active: Optional[bool] = True
    is_verified: Optional[bool] = False
    referral_code: Optional[str] = None
    referral_count: Optional[int] = 0
    developer_status: Optional[str] = "none"
    total_spending: Optional[float] = 0.0
    wallet_balance: Optional[float] = 0.0

    class Config:
        orm_mode = True


class AdminUsersResponse(BaseModel):
    items: list[AdminUserOut]
    total: int
    page: int
    page_size: int


class AdminReportOut(BaseModel):
    id: int
    created_at: datetime
    user_id: int
    user_email: str
    transaction_reference: str
    tx_type: str
    category: str
    reason: str
    status: str
    admin_note: Optional[str] = None
    resolved_at: Optional[datetime] = None
    class Config:
        orm_mode = True


class AdminReportsResponse(BaseModel):
    items: list[AdminReportOut]
    total: int
    page: int
    page_size: int


class AdminReportActionRequest(BaseModel):
    status: Optional[str] = None
    admin_note: Optional[str] = None


class AdjustWalletRequest(BaseModel):
    user_id: int
    amount: Decimal
    action: str  # "credit" or "debit"
    reason: str


class ReconcileTransactionRequest(BaseModel):
    reference: str
    note: Optional[str] = None


class ReconcileTransactionsBulkRequest(BaseModel):
    references: List[str]
    note: Optional[str] = None


class ServiceToggleUpdate(BaseModel):
    is_active: bool


class ServiceToggleOut(BaseModel):
    id: int
    service_name: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    class Config:
        orm_mode = True


class DataPlanUpdate(BaseModel):
    network: Optional[str] = None
    plan_code: Optional[str] = None
    plan_name: Optional[str] = None
    data_size: Optional[str] = None
    validity: Optional[str] = None
    base_price: Optional[Decimal] = None
    is_active: Optional[bool] = None
    # Admin can set an explicit display price; set to null to clear (fall back to margin).
    display_price: Optional[Decimal] = None
    clear_display_price: bool = False
    agent_price: Optional[Decimal] = None
    clear_agent_price: bool = False
    api_price: Optional[Decimal] = None
    clear_api_price: bool = False
    provider: Optional[str] = None
    provider_plan_id: Optional[str] = None
    data_type: Optional[str] = None
    clear_data_type: bool = False
    
    # New promo fields
    promo_active: Optional[bool] = None
    promo_old_price: Optional[Decimal] = None
    clear_promo_old_price: bool = False
    promo_label: Optional[str] = None
    clear_promo_label: bool = False
    cashback_amount: Optional[Decimal] = None
    clear_cashback_amount: bool = False
    cashback_label: Optional[str] = None
    clear_cashback_label: bool = False
    
    # Primary provider fields
    provider: Optional[str] = None
    provider_plan_id: Optional[str] = None

    # Fallback provider fields
    fallback_provider: Optional[str] = None
    clear_fallback_provider: bool = False
    fallback_provider_plan_id: Optional[str] = None
    clear_fallback_provider_plan_id: bool = False
    
    # Data type category
    data_type: Optional[str] = None
    clear_data_type: bool = False

    # Multi-dispatch / Bundle Splitting
    dispatch_count: Optional[int] = None
    dispatch_plan_id: Optional[str] = None
    clear_dispatch_plan_id: bool = False


class AdminDataPlanOut(BaseModel):
    id: int
    network: str
    plan_code: str
    plan_name: str
    data_size: str
    validity: str
    base_price: float
    display_price: Optional[float] = None
    agent_price: Optional[float] = None
    is_active: bool
    provider: Optional[str] = None
    provider_plan_id: Optional[str] = None
    fallback_provider: Optional[str] = None
    fallback_provider_plan_id: Optional[str] = None
    data_type: Optional[str] = None
    dispatch_count: int = 1
    dispatch_plan_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    promo_active: bool = False
    promo_old_price: Optional[float] = None
    promo_label: Optional[str] = None
    cashback_amount: Optional[float] = None
    cashback_label: Optional[str] = None

    class Config:
        orm_mode = True


class AdminAuditLogOut(BaseModel):
    id: int
    admin_email: str
    action: str
    target: Optional[str] = None
    details: Optional[dict] = None
    created_at: datetime
    class Config:
        orm_mode = True


class AdminAuditLogsResponse(BaseModel):
    items: list[AdminAuditLogOut]
    total: int
    page: int
    page_size: int


class AdminReferralOut(BaseModel):
    id: int
    referrer_id: int
    referrer_email: str
    referred_id: int
    referred_email: str
    status: str
    reward_amount: Decimal
    first_deposit_amount: Optional[Decimal] = None
    created_at: datetime
    class Config:
        orm_mode = True


class AdminReferralsResponse(BaseModel):
    items: list[AdminReferralOut]
    total: int
    page: int
    page_size: int


class UpdateReferralCodeRequest(BaseModel):
    user_id: int
    new_code: str


class AmbassadorVendorOut(BaseModel):
    vendor_id: int
    vendor_name: str
    vendor_email: str
    initial_deposit_amount: Optional[Decimal] = None
    is_ten_percent_paid: bool
    accumulated_gb: Decimal
    is_50gb_milestone_reached: bool
    is_milestone_bonus_paid: bool

class AmbassadorOut(BaseModel):
    id: int
    name: str
    email: str
    phone: Optional[str] = None
    referral_code: str
    total_vendors_onboarded: int
    vendors: list[AmbassadorVendorOut]
    
class AdminAmbassadorsResponse(BaseModel):
    items: list[AmbassadorOut]
    total: int
    page: int
    page_size: int

class AdminAgentOut(BaseModel):
    id: int
    name: str
    email: str
    phone: Optional[str] = None
    wallet_balance: Decimal
    cumulative_sales_gb: Decimal
    upgraded_at: Optional[datetime] = None

class AdminAgentsResponse(BaseModel):
    items: list[AdminAgentOut]
    total: int
    page: int
    page_size: int

class PayCommissionRequest(BaseModel):
    ambassador_id: int
    vendor_id: int
    commission_type: str # '10_PERCENT' or '50GB_MILESTONE'


class UpgradeApiUserResponse(BaseModel):
    user_id: int
    is_developer: bool
    developer_status: str
    role: str
    api_public_key: Optional[str] = None
    api_secret_key: Optional[str] = None


class UserPricingOverrideCreate(BaseModel):
    data_plan_id: int
    custom_price: Decimal


class UserPricingOverrideOut(BaseModel):
    id: int
    user_id: int
    data_plan_id: int
    custom_price: Decimal

    class Config:
        orm_mode = True


class DeveloperListItem(BaseModel):
    id: int
    full_name: Optional[str] = None
    email: str
    phone_number: Optional[str] = None
    state: Optional[str] = None
    brand: Optional[str] = None
    role: str
    is_developer: bool
    developer_status: str
    api_public_key: Optional[str] = None
    webhook_url: Optional[str] = None
    has_keys: bool
    wallet_balance: float
    total_api_orders: int
    successful_api_orders: int
    total_api_spent: float
    total_api_data_gb: float
    last_api_order_at: Optional[datetime] = None
    last_api_activity: Optional[datetime] = None
    created_at: Optional[datetime] = None


class DevelopersSummary(BaseModel):
    total_developers: int
    active_developers: int
    suspended_developers: int
    applied_developers: int
    total_api_volume_spent: float
    total_api_data_gb: float
    total_api_requests_count: int


class AdminDevelopersResponse(BaseModel):
    items: List[DeveloperListItem]
    total: int
    page: int
    page_size: int
    summary: DevelopersSummary


class DeveloperKeyResetResponse(BaseModel):
    user_id: int
    api_public_key: str
    api_secret_key: str


class DeveloperWebhookUpdate(BaseModel):
    webhook_url: Optional[str] = None


class DeveloperRegisterRequest(BaseModel):
    user_id: int

