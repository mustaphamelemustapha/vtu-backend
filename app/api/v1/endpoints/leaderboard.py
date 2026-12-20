from fastapi import APIRouter, Depends, HTTPException
import datetime
from sqlalchemy.orm import Session
from sqlalchemy import func, desc, text, String, and_

from app.core.database import get_db
from app.dependencies import get_current_user
from app.models import User, Transaction, TransactionStatus, TransactionType
from app.schemas.leaderboard import LeaderboardResponse, LeaderboardUser

router = APIRouter()

@router.get("/", response_model=LeaderboardResponse)
def get_leaderboard(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Get current month's start date
    now = datetime.datetime.utcnow()
    start_of_month = datetime.datetime(now.year, now.month, 1)

    # Get top 10 users based on total successful transaction amount for the current month
    valid_tx_types = ['data', 'airtime', 'cable', 'electricity', 'exam']
    is_not_sandbox_tx = and_(
        ~func.lower(func.coalesce(Transaction.provider, "")).startswith("sandbox"),
        func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
    )
    top_users_query = (
        db.query(
            User.id,
            User.full_name,
            User.email,
            User.profile_image_url,
            func.sum(Transaction.amount).label("score"),
        )
        .join(Transaction, User.id == Transaction.user_id)
        .filter(Transaction.status == TransactionStatus.SUCCESS)
        .filter(Transaction.created_at >= start_of_month)
        .filter(func.lower(Transaction.tx_type.cast(String)).in_(valid_tx_types))
        .filter(func.lower(User.role.cast(String)) != "admin")
        .filter(is_not_sandbox_tx)
        .group_by(User.id, User.full_name, User.email, User.profile_image_url)
        .order_by(desc("score"))
        .limit(10)
        .all()
    )

    top_users = []
    current_user_data = None

    for rank, record in enumerate(top_users_query, start=1):
        raw_name = (record.full_name or "").strip()
        fallback_name = (record.email or "Member").split("@")[0]
        full_name = raw_name if raw_name else fallback_name
        first_name = full_name.split(" ")[0]
        lb_user = LeaderboardUser(
            id=record.id,
            username=first_name,
            profile_image_url=record.profile_image_url,
            rank=rank,
            score=float(record.score or 0),
        )
        top_users.append(lb_user)
        if record.id == user.id:
            current_user_data = lb_user

    # If current user is not in top 10, fetch their rank
    if not current_user_data:
        user_score_query = (
            db.query(func.sum(Transaction.amount))
            .filter(Transaction.user_id == user.id)
            .filter(Transaction.status == TransactionStatus.SUCCESS)
            .filter(Transaction.created_at >= start_of_month)
            .filter(func.lower(Transaction.tx_type.cast(String)).in_(valid_tx_types))
            .filter(is_not_sandbox_tx)
            .scalar()
        )
        user_score = float(user_score_query or 0)

        subq = (
            db.query(
                Transaction.user_id,
                func.sum(Transaction.amount).label("total_amount"),
            )
            .join(User, User.id == Transaction.user_id)
            .filter(Transaction.status == TransactionStatus.SUCCESS)
            .filter(Transaction.created_at >= start_of_month)
            .filter(func.lower(Transaction.tx_type.cast(String)).in_(valid_tx_types))
            .filter(func.lower(User.role.cast(String)) != "admin")
            .filter(is_not_sandbox_tx)
            .group_by(Transaction.user_id)
            .subquery()
        )

        higher_scores_count = (
            db.query(func.count(subq.c.user_id))
            .filter(subq.c.total_amount > user_score)
            .scalar()
        )

        user_rank = (higher_scores_count or 0) + 1
        raw_name = (user.full_name or "").strip()
        fallback_name = (user.email or "Member").split("@")[0]
        full_name = raw_name if raw_name else fallback_name
        first_name = full_name.split(" ")[0]

        current_user_data = LeaderboardUser(
            id=user.id,
            username=first_name,
            profile_image_url=user.profile_image_url,
            rank=user_rank,
            score=user_score,
        )

    return LeaderboardResponse(
        top_users=top_users,
        current_user=current_user_data
    )
