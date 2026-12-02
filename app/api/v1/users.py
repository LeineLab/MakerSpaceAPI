from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from passlib.context import CryptContext
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.auth.deps import get_current_device, require_admin_user, require_checkout_device, require_session_user
from app.auth.jwt import create_link_token
from app.config import settings
from app.database import get_db
from app.models.machine import Machine, MachineAuthorization, MachineTermsAcceptance, current_terms
from app.models.rental import Rental
from app.models.session import MachineSession
from app.models.transaction import Transaction
from app.models.user import User, UserCardAlias, resolve_nfc_id
from app.schemas.common import HTTP_400, HTTP_404, HTTP_409, MessageResponse
from app.schemas.transaction import MeTransactionResponse
from app.services.audit import audit
from app.schemas.user import (
    LinkTokenResponse, TermsAccept, UserAuthResponse, UserCreate, UserLinkOidc,
    UserMeMachineResponse, UserMeRentalResponse, UserMeSessionResponse,
    UserResponse, UserTransferRequest, UserUpdate,
)

router = APIRouter()

_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")


# ---------------------------------------------------------------------------
# Self-service: GET /users/me and sub-resources
# ---------------------------------------------------------------------------

def _me_user(user: dict, db: Session) -> User:
    """Return the DB user for the current OIDC session, or raise 404."""
    db_user = db.query(User).filter(User.oidc_sub == user.get("sub")).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="No NFC card linked to your account")
    return db_user


@router.get("/me", response_model=UserResponse, responses={**HTTP_404})
def get_me(
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Return the current user's own profile (requires a linked NFC card)."""
    return _me_user(user, db)


@router.delete("/me/oidc", response_model=MessageResponse, responses={**HTTP_404})
def unlink_me_oidc(
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Unlink the current OIDC account from its NFC card. The card record is kept.

    Also frees all alias tags, so they can be registered as new cards.
    """
    db_user = _me_user(user, db)
    db_user.oidc_sub = None
    db.query(UserCardAlias).filter(UserCardAlias.user_id == db_user.id).delete()
    db.commit()
    return {"detail": "Card unlinked successfully"}


@router.get("/me/aliases", response_model=list[int], responses={**HTTP_404})
def get_me_aliases(
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """List the NFC ids of the alias tags currently linked to the current user."""
    db_user = _me_user(user, db)
    return [
        a.alias_id
        for a in db.query(UserCardAlias).filter(UserCardAlias.user_id == db_user.id).all()
    ]


@router.delete("/me/aliases", response_model=MessageResponse, responses={**HTTP_404})
def unlink_me_aliases(
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Unlink all alias tags from the current user, freeing them for new registration."""
    db_user = _me_user(user, db)
    db.query(UserCardAlias).filter(UserCardAlias.user_id == db_user.id).delete()
    db.commit()
    return {"detail": "Alias cards unlinked successfully"}


@router.get("/me/transactions", response_model=list[MeTransactionResponse], responses={**HTTP_404})
def get_me_transactions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Transaction history for the currently logged-in user."""
    db_user = _me_user(user, db)
    txns = (
        db.query(Transaction)
        .filter(Transaction.user_id == db_user.id)
        .order_by(Transaction.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [
        MeTransactionResponse(
            id=t.id,
            amount=t.amount,
            type=t.type,
            note=t.note,
            machine_name=t.machine.name if t.machine else None,
            created_at=t.created_at,
        )
        for t in txns
    ]


@router.get("/me/rentals", response_model=list[UserMeRentalResponse], responses={**HTTP_404})
def get_me_rentals(
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Currently rented items for the logged-in user."""
    db_user = _me_user(user, db)
    rentals = (
        db.query(Rental)
        .filter(Rental.user_id == db_user.id, Rental.returned_at.is_(None))
        .order_by(Rental.rented_at.desc())
        .all()
    )
    return [
        UserMeRentalResponse(
            rental_id=r.id,
            item_name=r.item.name,
            uhf_tid=r.item.uhf_tid,
            rented_at=r.rented_at,
        )
        for r in rentals
    ]


@router.get("/me/machines", response_model=list[UserMeMachineResponse], responses={**HTTP_404})
def get_me_machines(
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Machines the logged-in user is authorized to use."""
    db_user = _me_user(user, db)
    auths = (
        db.query(MachineAuthorization)
        .join(Machine, Machine.id == MachineAuthorization.machine_id)
        .filter(MachineAuthorization.user_id == db_user.id, Machine.active.is_(True))
        .order_by(Machine.name)
        .all()
    )
    accepted = {
        (r.machine_id, r.version)
        for r in db.query(MachineTermsAcceptance).filter(MachineTermsAcceptance.user_id == db_user.id)
    }
    result = []
    for a in auths:
        terms = current_terms(db, a.machine.id)
        result.append(UserMeMachineResponse(
            machine_id=a.machine.id,
            machine_name=a.machine.name,
            machine_slug=a.machine.slug,
            price_per_login=a.price_per_login,
            price_per_minute=a.price_per_minute,
            booking_interval=a.booking_interval,
            terms_version=terms.version if terms else None,
            terms_text=terms.text if terms else None,
            terms_accepted=terms is None or (a.machine.id, terms.version) in accepted,
        ))
    return result


@router.post("/me/machines/{slug}/terms/accept", response_model=MessageResponse, responses={**HTTP_404, **HTTP_409})
def accept_machine_terms(
    slug: str,
    body: TermsAccept,
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Accept the machine's current terms version (409 if a newer version was published meanwhile)."""
    db_user = _me_user(user, db)
    machine = db.query(Machine).filter(Machine.slug == slug, Machine.active.is_(True)).first()
    terms = current_terms(db, machine.id) if machine else None
    if not machine or not terms:
        raise HTTPException(status_code=404, detail="No terms of use for this machine")
    if body.version != terms.version:
        raise HTTPException(status_code=409, detail="Terms have changed, please review the current version")
    exists = (
        db.query(MachineTermsAcceptance)
        .filter(
            MachineTermsAcceptance.machine_id == machine.id,
            MachineTermsAcceptance.user_id == db_user.id,
            MachineTermsAcceptance.version == terms.version,
        )
        .first()
    )
    if not exists:
        db.add(MachineTermsAcceptance(machine_id=machine.id, user_id=db_user.id, version=terms.version))
        db.commit()
    return {"detail": "Terms accepted"}


@router.get("/me/sessions", response_model=list[UserMeSessionResponse], responses={**HTTP_404})
def get_me_sessions(
    limit: int = Query(default=10, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: dict = Depends(require_session_user),
    db: Session = Depends(get_db),
):
    """Machine session history for the logged-in user, newest first."""
    db_user = _me_user(user, db)
    sessions = (
        db.query(MachineSession)
        .filter(MachineSession.user_id == db_user.id)
        .order_by(MachineSession.start_time.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    costs: dict[int, Decimal] = {}
    session_ids = [s.id for s in sessions]
    if session_ids:
        for sid, total in (
            db.query(Transaction.session_id, func.sum(Transaction.amount))
            .filter(Transaction.session_id.in_(session_ids))
            .group_by(Transaction.session_id)
            .all()
        ):
            costs[sid] = Decimal(str(total or 0))

    result = []
    for s in sessions:
        duration = int((s.end_time - s.start_time).total_seconds()) if s.end_time else None
        cost = max(-costs.get(s.id, Decimal("0.00")), Decimal("0.00"))
        result.append(UserMeSessionResponse(
            id=s.id,
            machine_name=s.machine.name,
            machine_slug=s.machine.slug,
            start_time=s.start_time,
            end_time=s.end_time,
            duration_seconds=duration,
            total_cost=cost,
        ))
    return result


# ---------------------------------------------------------------------------
# Device endpoints
# ---------------------------------------------------------------------------

@router.post("/{nfc_id}/connect-link", response_model=LinkTokenResponse, responses={**HTTP_404, **HTTP_409})
def generate_connect_link(
    nfc_id: int,
    device: Machine = Depends(get_current_device),
    db: Session = Depends(get_db),
):
    """Generate a short-lived OIDC linking URL for an NFC card (device token required)."""
    if db.query(UserCardAlias).filter(UserCardAlias.alias_id == nfc_id).first():
        raise HTTPException(status_code=409, detail="Card already linked to an OIDC account")
    user = db.query(User).filter(User.id == nfc_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.oidc_sub:
        raise HTTPException(status_code=409, detail="Card already linked to an OIDC account")
    token = create_link_token(nfc_id)
    return {"url": f"{settings.BASE_URL}/auth/connect/{token}"}


@router.get("/nfc/{nfc_id}", response_model=UserAuthResponse, responses={**HTTP_404})
def authenticate_nfc(
    nfc_id: int,
    device: Machine = Depends(get_current_device),
    db: Session = Depends(get_db),
):
    """Authenticate a user by NFC card UID. Returns name and balance.

    If nfc_id is an alias tag, the main tag's UID and data are returned instead.
    """
    nfc_id = resolve_nfc_id(db, nfc_id)
    user = db.query(User).filter(User.id == nfc_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.post("", response_model=UserResponse, status_code=201, responses={**HTTP_409})
def create_user(
    body: UserCreate,
    device: Machine = Depends(require_checkout_device),
    db: Session = Depends(get_db),
):
    """Create a new user by NFC card UID (checkout devices only)."""
    existing = db.query(User).filter(User.id == body.id).first()
    if existing:
        raise HTTPException(status_code=409, detail="User with this NFC ID already exists")
    user = User(id=body.id, name=body.name, created_at=datetime.now(UTC).replace(tzinfo=None))
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _do_transfer(old_id: int, new_id: int, db: Session) -> "User":
    """Move all data from old_id to new_id.

    If new_id already has a user record, the two are merged:
    - Balances are summed on old_id.
    - All transactions, sessions and rentals from new_id are re-attributed to old_id.
    - Machine authorizations from new_id that don't conflict are moved to old_id;
      duplicates (same machine) are dropped (old_id's settings take priority).
    - Rental permission is kept from old_id if it exists, otherwise taken from new_id.
    - new_id's user record is then deleted.
    Finally old_id is renamed to new_id; ON UPDATE CASCADE propagates the change to
    all remaining FK references.
    """
    if old_id == new_id:
        raise HTTPException(status_code=400, detail="Source and target card ID are the same")

    old_user = db.query(User).filter(User.id == old_id).first()
    if not old_user:
        raise HTTPException(status_code=404, detail="Source user not found")

    new_user = db.query(User).filter(User.id == new_id).first()
    if new_user:
        # Expunge both from the ORM identity map so subsequent raw SQL
        # operations don't leave stale objects that could cause flush conflicts.
        db.expunge(old_user)
        db.expunge(new_user)

        # 1. Merge balance into old_id
        # Bind as str: some DB drivers (e.g. sqlite3) can't bind decimal.Decimal directly.
        db.execute(
            text("UPDATE users SET balance = balance + :b WHERE id = :old"),
            {"b": str(new_user.balance), "old": old_id},
        )

        # 2. Re-attribute transactions (both as owner and as peer)
        db.execute(
            text("UPDATE transactions SET user_id = :old WHERE user_id = :new"),
            {"old": old_id, "new": new_id},
        )
        db.execute(
            text("UPDATE transactions SET peer_user_id = :old WHERE peer_user_id = :new"),
            {"old": old_id, "new": new_id},
        )

        # 3. Re-attribute machine sessions
        db.execute(
            text("UPDATE machine_sessions SET user_id = :old WHERE user_id = :new"),
            {"old": old_id, "new": new_id},
        )

        # 4. Merge machine authorizations — move non-conflicting ones, drop duplicates
        old_machine_ids = {
            row[0]
            for row in db.execute(
                text("SELECT machine_id FROM machine_authorizations WHERE user_id = :old"),
                {"old": old_id},
            ).fetchall()
        }
        for (mid,) in db.execute(
            text("SELECT machine_id FROM machine_authorizations WHERE user_id = :new"),
            {"new": new_id},
        ).fetchall():
            if mid not in old_machine_ids:
                db.execute(
                    text(
                        "UPDATE machine_authorizations SET user_id = :old"
                        " WHERE machine_id = :mid AND user_id = :new"
                    ),
                    {"old": old_id, "mid": mid, "new": new_id},
                )
        db.execute(
            text("DELETE FROM machine_authorizations WHERE user_id = :new"),
            {"new": new_id},
        )

        # 5. Re-attribute rentals
        db.execute(
            text("UPDATE rentals SET user_id = :old WHERE user_id = :new"),
            {"old": old_id, "new": new_id},
        )

        # 6. Rental permission: keep old_id's if present, otherwise migrate new_id's
        has_old_perm = db.execute(
            text("SELECT 1 FROM rental_permissions WHERE user_id = :old"), {"old": old_id}
        ).first()
        if not has_old_perm:
            db.execute(
                text("UPDATE rental_permissions SET user_id = :old WHERE user_id = :new"),
                {"old": old_id, "new": new_id},
            )
        else:
            db.execute(
                text("DELETE FROM rental_permissions WHERE user_id = :new"), {"new": new_id}
            )

        # 6b. Terms acceptances: carry over the ones old_id doesn't have yet
        # (PK machine_id, user_id, version), drop the rest
        db.execute(
            text(
                "UPDATE machine_terms_acceptances SET user_id = :old"
                " WHERE user_id = :new AND NOT EXISTS ("
                "  SELECT 1 FROM (SELECT machine_id, version FROM machine_terms_acceptances"
                "   WHERE user_id = :old) o"
                "  WHERE o.machine_id = machine_terms_acceptances.machine_id"
                "  AND o.version = machine_terms_acceptances.version)"
            ),
            {"old": old_id, "new": new_id},
        )
        db.execute(
            text("DELETE FROM machine_terms_acceptances WHERE user_id = :new"), {"new": new_id}
        )

        # 7. Remove the now-empty new_id user record
        db.execute(text("DELETE FROM users WHERE id = :new"), {"new": new_id})
        db.flush()

    # Rename old_id → new_id; ON UPDATE CASCADE propagates to all remaining FKs
    db.execute(
        text("UPDATE users SET id = :new_id WHERE id = :old_id"),
        {"new_id": new_id, "old_id": old_id},
    )
    db.commit()
    db.expire_all()

    return db.query(User).filter(User.id == new_id).first()


@router.post("/{old_nfc_id}/transfer", response_model=UserResponse, responses={**HTTP_400, **HTTP_404, **HTTP_409})
def transfer_card(
    old_nfc_id: int,
    body: UserTransferRequest,
    admin: dict = Depends(require_admin_user),
    db: Session = Depends(get_db),
):
    """Transfer all balance, authorizations and history from one NFC card to another (admin only)."""
    for cid in (old_nfc_id, body.new_id):
        if db.query(UserCardAlias).filter(UserCardAlias.alias_id == cid).first():
            raise HTTPException(
                status_code=400, detail="Card is currently registered as an alias tag"
            )
    result = _do_transfer(old_nfc_id, body.new_id, db)
    # _do_transfer commits itself, so this entry is stored right after the transfer
    audit(db, admin.get("sub"), "user.card_transferred", "user", old_nfc_id, old_id=old_nfc_id, new_id=body.new_id)
    db.commit()
    return result


@router.get("", response_model=list[UserResponse])
def list_users(
    admin: dict = Depends(require_admin_user),
    db: Session = Depends(get_db),
):
    """List all users (admin only)."""
    return db.query(User).order_by(User.created_at).all()


@router.get("/{nfc_id}", response_model=UserResponse, responses={**HTTP_404})
def get_user(
    nfc_id: int,
    admin: dict = Depends(require_admin_user),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == nfc_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.put("/{nfc_id}", response_model=UserResponse, responses={**HTTP_404, **HTTP_409})
def update_user(
    nfc_id: int,
    body: UserUpdate,
    admin: dict = Depends(require_admin_user),
    db: Session = Depends(get_db),
):
    """Update user name and/or OIDC sub (admin only). Send empty string to unlink OIDC."""
    user = db.query(User).filter(User.id == nfc_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    before = {"name": user.name, "oidc_sub": user.oidc_sub}
    if body.name is not None:
        user.name = body.name or None
    if body.oidc_sub is not None:
        new_sub = body.oidc_sub.strip() or None
        if new_sub:
            existing = db.query(User).filter(User.oidc_sub == new_sub, User.id != nfc_id).first()
            if existing:
                raise HTTPException(status_code=409, detail="OIDC sub already linked to another user")
        user.oidc_sub = new_sub
    after = {"name": user.name, "oidc_sub": user.oidc_sub}
    changes = {k: {"from": before[k], "to": after[k]} for k in before if before[k] != after[k]}
    if changes:
        audit(db, admin.get("sub"), "user.updated", "user", nfc_id, **changes)
    db.commit()
    db.refresh(user)
    return user


@router.put("/{nfc_id}/oidc", response_model=UserResponse, responses={**HTTP_404, **HTTP_409})
def link_oidc(
    nfc_id: int,
    body: UserLinkOidc,
    admin: dict = Depends(require_admin_user),
    db: Session = Depends(get_db),
):
    """Link an OIDC sub claim to a user card."""
    user = db.query(User).filter(User.id == nfc_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    oidc_sub = body.oidc_sub
    existing = db.query(User).filter(User.oidc_sub == oidc_sub, User.id != nfc_id).first()
    if existing:
        raise HTTPException(status_code=409, detail="OIDC sub already linked to another user")
    audit(db, admin.get("sub"), "user.oidc_linked", "user", nfc_id, previous=user.oidc_sub, new=oidc_sub)
    user.oidc_sub = oidc_sub
    db.commit()
    db.refresh(user)
    return user
