"""
New Homes Lead Tracker API
FastAPI backend with CINC integration
"""

from fastapi import FastAPI, HTTPException, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from typing import Optional, List
from datetime import datetime, timedelta, timezone
from enum import Enum
from jose import JWTError, jwt
from passlib.context import CryptContext
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import sqlite3
import requests
import csv
import io
import os
import re
import uuid
from contextlib import contextmanager, asynccontextmanager
from collections import defaultdict

scheduler = AsyncIOScheduler(timezone=os.getenv("TZ", "America/New_York"))

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events"""
    # Startup: Initialize database only if tables don't exist
    with get_db() as conn:
        cursor = conn.cursor()
        # Check if visitors table exists
        table_check = cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='visitors'"
        ).fetchone()

        if not table_check:
            # Database is empty, run schema
            print("Initializing database schema...")
            with open("schema.sql", "r") as f:
                conn.executescript(f.read())
            print("Database schema initialized successfully")
        else:
            print("Database already initialized")

    # Initialize super admin
    initialize_super_admin()

    # Ensure the "Sub" placeholder agent exists (admins log substitute traffic under it)
    ensure_sub_agent()

    # Run the represented-visitor 60-day follow-up check once a day
    scheduler.add_job(
        check_represented_followups,
        CronTrigger(hour=8, minute=0),
        id="represented_followup_check",
        replace_existing=True,
    )
    scheduler.start()

    yield  # Application runs

    # Shutdown: Add any cleanup here if needed
    scheduler.shutdown()
    print("Application shutting down")

app = FastAPI(title="New Homes Lead Tracker", version="1.0.0", lifespan=lifespan)

# CORS for frontend access
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configuration
DATABASE_PATH = os.getenv("DATABASE_PATH", "leads.db")
ZAPIER_WEBHOOK_URL = os.getenv("ZAPIER_WEBHOOK_URL", "")  # Zapier webhook for lead sync
ZAPIER_REPRESENTED_FOLLOWUP_WEBHOOK_URL = os.getenv("ZAPIER_REPRESENTED_FOLLOWUP_WEBHOOK_URL", "")  # Zapier webhook for 60-day represented follow-up emails

# Security Configuration
SECRET_KEY = os.getenv("JWT_SECRET_KEY", "your-secret-key-change-this-in-production")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 480  # 8 hours

# Super Admin Configuration
SUPER_ADMIN_USERNAME = os.getenv("SUPER_ADMIN_USERNAME", "superadmin")
SUPER_ADMIN_PASSWORD = os.getenv("SUPER_ADMIN_PASSWORD", "ChangeMeOnFirstLogin123!")
SUPER_ADMIN_EMAIL = os.getenv("SUPER_ADMIN_EMAIL", "admin@example.com")

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# OAuth2 scheme
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

# Database connection manager
@contextmanager
def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

# Validation Enums
class UserRole(str, Enum):
    SUPER_ADMIN = "super_admin"
    ADMIN = "admin"
    USER = "user"

class PurchaseTimeline(str, Enum):
    ZERO_TO_THREE = "0-3 months"
    THREE_TO_SIX = "3-6 months"
    SIX_TO_TWELVE = "6-12 months"
    TWELVE_PLUS = "12+ months"

class Occupation(str, Enum):
    MILITARY = "Military"
    SRNS = "SRNS (DOE)"
    HEALTHCARE = "Healthcare"
    EDUCATION = "Education"
    FACTORY = "Factory/Distribution"
    RETIRED = "Retired"
    WORK_FROM_HOME = "Work from home"
    OTHER = "Other"

class DiscoveryMethod(str, Enum):
    BBH_WEBSITE = "BBH website"
    BHHS_WEBSITE = "BHHS website"
    ZILLOW_REALTOR = "Zillow/REALTOR.com/Homes.com/similar"
    CURRENT_RESIDENT = "Current resident"
    SOCIAL_MEDIA = "Social media"
    SITE_AGENT = "Site agent"
    COBROKER = "Cobroker"
    WORD_OF_MOUTH = "Word of Mouth"
    RADIO_TV = "Radio/TV ad"
    SIGNS_DRIVE_BY = "Signs/Drive by"

class PriceRange(str, Enum):
    UNDER_200K = "Under $200k"
    RANGE_200K_300K = "$200k-$300k"
    RANGE_300K_400K = "$300k-$400k"
    RANGE_400K_500K = "$400k-$500k"
    RANGE_500K_600K = "$500k-$600k"
    RANGE_600K_700K = "$600k-$700k"
    RANGE_700K_800K = "$700k-$800k"
    RANGE_800K_900K = "$800k-$900k"
    RANGE_900K_1M = "$900k-$1M"
    OVER_1M = "$1M+"

class SortField(str, Enum):
    CREATED_AT = "created_at"
    BUYER_NAME = "buyer_name"
    SITE = "site"
    UPDATED_AT = "updated_at"


class SortOrder(str, Enum):
    ASC = "asc"
    DESC = "desc"


class ProtectionStatus(str, Enum):
    PROTECTED = "protected"    # represented, < 60 days since visit
    EXPIRED = "expired"        # represented, >= 60 days since visit
    NONE = "none"              # not represented — protection doesn't apply

# Helper Functions for Validation
def validate_phone_number(phone: str) -> str:
    """Validate and normalize phone number"""
    if not phone:
        return phone
    # Remove all non-digit characters
    cleaned = re.sub(r'\D', '', phone)
    if len(cleaned) < 10:
        raise ValueError("Phone number must be at least 10 digits")
    return cleaned

def sanitize_string(value: str, max_length: int = 255) -> str:
    """Sanitize string input"""
    if not value:
        return value
    # Remove leading/trailing whitespace
    cleaned = value.strip()
    # Limit length
    if len(cleaned) > max_length:
        raise ValueError(f"Input exceeds maximum length of {max_length} characters")
    return cleaned

# Pydantic Models
class Token(BaseModel):
    access_token: str
    token_type: str
    role: str
    username: str
    agent_id: Optional[int] = None

class UserInDB(BaseModel):
    id: int
    username: str
    role: str
    agent_id: Optional[int] = None
    active: bool

class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=50, pattern="^[a-zA-Z0-9_-]+$")
    password: str = Field(..., min_length=8, max_length=100)
    email: Optional[EmailStr] = None
    role: UserRole
    agent_id: Optional[int] = Field(None, gt=0)

    @field_validator('username')
    @classmethod
    def username_alphanumeric(cls, v):
        if not re.match(r'^[a-zA-Z0-9_-]+$', v):
            raise ValueError('Username must contain only letters, numbers, underscores, and hyphens')
        return v.lower()

    @field_validator('password')
    @classmethod
    def password_strength(cls, v):
        if len(v) < 8:
            raise ValueError('Password must be at least 8 characters')
        if not re.search(r'[A-Za-z]', v):
            raise ValueError('Password must contain at least one letter')
        if not re.search(r'[0-9]', v):
            raise ValueError('Password must contain at least one number')
        return v

class UserUpdate(BaseModel):
    email: Optional[EmailStr] = None
    password: Optional[str] = Field(None, min_length=8, max_length=100)
    role: Optional[UserRole] = None
    agent_id: Optional[int] = Field(None, gt=0)
    active: Optional[bool] = None

    @field_validator('password')
    @classmethod
    def password_strength(cls, v):
        if v is None:
            return v
        if len(v) < 8:
            raise ValueError('Password must be at least 8 characters')
        if not re.search(r'[A-Za-z]', v):
            raise ValueError('Password must contain at least one letter')
        if not re.search(r'[0-9]', v):
            raise ValueError('Password must contain at least one number')
        return v

class ProfileUpdate(BaseModel):
    """Model for users updating their own profile"""
    email: Optional[EmailStr] = None

class PasswordChange(BaseModel):
    """Model for changing password"""
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=6, max_length=100)

class VisitorCreate(BaseModel):
    # Required fields (always)
    buyer_name: str = Field(..., min_length=2, max_length=255)
    secondary_visitor: Optional[str] = Field(None, max_length=255)  # Optional secondary visitor name
    first_visit: bool = Field(...)
    represented: bool = Field(...)
    capturing_agent_id: Optional[int] = Field(None, gt=0)  # Optional - will be set from user's agent_id if not provided
    site: str = Field(..., min_length=1, max_length=100)

    # Conditionally required (*not required if represented)
    buyer_email: Optional[EmailStr] = None
    buyer_phone: Optional[str] = Field(None, min_length=10, max_length=20)

    # Interests (multiple selection)
    interested_in: Optional[List[str]] = None  # ["Estate", "Signature", "TownHome"]

    # Timeline
    purchase_timeline: Optional[PurchaseTimeline] = None

    # Representation details
    cobroker_name: Optional[str] = Field(None, max_length=255)
    cobroker_email: Optional[EmailStr] = None

    # Location
    is_local: Optional[bool] = True
    buyer_state: Optional[str] = Field(None, max_length=50)

    # Occupation
    occupation: Optional[Occupation] = None
    occupation_other: Optional[str] = Field(None, max_length=100)

    # Discovery method
    discovery_method: Optional[DiscoveryMethod] = None

    # Builder preferences (multiple selection)
    builders_requested: Optional[List[str]] = None  # ["Bill Beazley Homes", "Crawford Construction", "Pierwood Construction"]

    # Sales status (updateable)
    offer_on_table: bool = False
    finalized_contracts: bool = False

    # Notes (updateable)
    notes: Optional[str] = Field(None, max_length=5000)

    # Legacy fields (keeping for backward compatibility)
    price_range: Optional[PriceRange] = None
    location_looking: Optional[str] = Field(None, max_length=255)
    location_current: Optional[str] = Field(None, max_length=255)
    agent_name: Optional[str] = Field(None, max_length=255)

    @field_validator('buyer_name')
    @classmethod
    def validate_buyer_name(cls, v):
        return sanitize_string(v, 255)

    @field_validator('buyer_phone')
    @classmethod
    def validate_buyer_phone(cls, v):
        if v:
            return validate_phone_number(v)
        return v

    @model_validator(mode='after')
    def validate_conditional_fields(self):
        """Validate conditional requirements based on represented status"""
        # Note: Email and phone are no longer required as placeholders are auto-generated
        # - Empty email generates: {uuid}@noemail.com
        # - Empty phone generates: 5555555555 (for webhook only)

        # If not local, buyer_state should be provided
        if not self.is_local and not self.buyer_state:
            raise ValueError('State is required when buyer is not local')

        # If occupation is "Other", occupation_other should be provided
        if self.occupation == Occupation.OTHER and not self.occupation_other:
            raise ValueError('Please specify occupation when "Other" is selected')

        return self

    @field_validator('interested_in')
    @classmethod
    def validate_interested_in(cls, v):
        """Validate interested_in list"""
        if v:
            valid_options = ["Estate", "Signature", "TownHome"]
            for item in v:
                if item not in valid_options:
                    raise ValueError(f'Invalid interest option: {item}')
        return v

    @field_validator('builders_requested')
    @classmethod
    def validate_builders(cls, v):
        """Validate builders_requested list"""
        if v:
            valid_builders = ["Bill Beazley Homes", "Crawford Construction", "Pierwood Construction"]
            for item in v:
                if item not in valid_builders:
                    raise ValueError(f'Invalid builder option: {item}')
        return v

    @field_validator('location_looking', 'location_current', 'agent_name', 'site', 'cobroker_name', 'buyer_state', 'occupation_other')
    @classmethod
    def validate_strings(cls, v):
        if v is None:
            return v
        return sanitize_string(v, 255)

    @field_validator('notes')
    @classmethod
    def validate_notes(cls, v):
        if v is None:
            return v
        return sanitize_string(v, 5000)

class VisitorUpdate(BaseModel):
    buyer_name: Optional[str] = Field(None, min_length=2, max_length=255)
    secondary_visitor: Optional[str] = Field(None, max_length=255)
    buyer_email: Optional[EmailStr] = None
    buyer_phone: Optional[str] = Field(None, min_length=10, max_length=20)
    first_visit: Optional[bool] = None
    represented: Optional[bool] = None
    cobroker_name: Optional[str] = Field(None, max_length=255)
    cobroker_email: Optional[EmailStr] = None
    is_local: Optional[bool] = None
    buyer_state: Optional[str] = Field(None, max_length=50)
    occupation: Optional[Occupation] = None
    occupation_other: Optional[str] = Field(None, max_length=100)
    discovery_method: Optional[DiscoveryMethod] = None
    interested_in: Optional[List[str]] = None
    builders_requested: Optional[List[str]] = None
    purchase_timeline: Optional[PurchaseTimeline] = None
    offer_on_table: Optional[bool] = None
    finalized_contracts: Optional[bool] = None
    price_range: Optional[PriceRange] = None
    location_looking: Optional[str] = Field(None, max_length=255)
    location_current: Optional[str] = Field(None, max_length=255)
    site: Optional[str] = Field(None, min_length=1, max_length=100)

    @field_validator('buyer_name')
    @classmethod
    def validate_buyer_name(cls, v):
        if v is None:
            return v
        return sanitize_string(v, 255)

    @field_validator('buyer_phone')
    @classmethod
    def validate_buyer_phone(cls, v):
        if v:
            return validate_phone_number(v)
        return v

    @field_validator('interested_in')
    @classmethod
    def validate_interested_in(cls, v):
        if v:
            valid_options = ["Estate", "Signature", "TownHome"]
            for item in v:
                if item not in valid_options:
                    raise ValueError(f'Invalid interest option: {item}')
        return v

    @field_validator('builders_requested')
    @classmethod
    def validate_builders(cls, v):
        if v:
            valid_builders = ["Bill Beazley Homes", "Crawford Construction", "Pierwood Construction"]
            for item in v:
                if item not in valid_builders:
                    raise ValueError(f'Invalid builder option: {item}')
        return v

    @field_validator('location_looking', 'location_current', 'site', 'cobroker_name', 'buyer_state', 'occupation_other')
    @classmethod
    def validate_strings(cls, v):
        if v is None:
            return v
        return sanitize_string(v, 255)

class NoteCreate(BaseModel):
    visitor_id: int = Field(..., gt=0)
    agent_id: int = Field(..., gt=0)
    note: str = Field(..., min_length=1, max_length=2000)

    @field_validator('note')
    @classmethod
    def validate_note(cls, v):
        return sanitize_string(v, 2000)

class AgentCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    cinc_id: str = Field(..., min_length=1, max_length=50)
    site: str = Field(..., min_length=1, max_length=100)
    email: Optional[EmailStr] = None
    phone: Optional[str] = Field(None, max_length=20)

    @field_validator('name', 'site')
    @classmethod
    def validate_strings(cls, v):
        return sanitize_string(v, 255)

    @field_validator('phone')
    @classmethod
    def validate_phone(cls, v):
        if v is None:
            return v
        return validate_phone_number(v)

class AgentCreateNew(BaseModel):
    """Model for creating agents with many-to-many site relationships"""
    name: str = Field(..., min_length=2, max_length=255)
    cinc_id: str = Field(..., min_length=1, max_length=50)
    email: Optional[EmailStr] = None
    phone: Optional[str] = Field(None, max_length=20)
    sites: Optional[List[str]] = []

class AgentUpdate(BaseModel):
    """Model for updating agents"""
    name: Optional[str] = Field(None, min_length=2, max_length=255)
    cinc_id: Optional[str] = Field(None, min_length=1, max_length=50)
    email: Optional[EmailStr] = None
    phone: Optional[str] = Field(None, max_length=20)
    sites: Optional[List[str]] = None
    active: Optional[bool] = None

class PaginatedResponse(BaseModel):
    """Generic paginated response"""
    items: List[dict]
    total: int
    page: int
    page_size: int
    total_pages: int

# Authentication Helper Functions
def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify password against hash"""
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password: str) -> str:
    """Hash password"""
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    """Create JWT access token"""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def authenticate_user(username: str, password: str) -> Optional[dict]:
    """Authenticate user and return user data"""
    with get_db() as conn:
        cursor = conn.cursor()
        user = cursor.execute(
            "SELECT id, username, password_hash, role, agent_id, active FROM users WHERE username = ? AND active = 1",
            (username,)
        ).fetchone()

        if not user:
            return None

        if not verify_password(password, user["password_hash"]):
            return None

        # Update last login
        cursor.execute(
            "UPDATE users SET last_login = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), user["id"])
        )

        return {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "agent_id": user["agent_id"],
            "active": user["active"]
        }

async def get_current_user(token: str = Depends(oauth2_scheme)) -> UserInDB:
    """Get current authenticated user from JWT token"""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    with get_db() as conn:
        cursor = conn.cursor()
        user = cursor.execute(
            "SELECT id, username, role, agent_id, active FROM users WHERE username = ? AND active = 1",
            (username,)
        ).fetchone()

        if user is None:
            raise credentials_exception

        return UserInDB(
            id=user["id"],
            username=user["username"],
            role=user["role"],
            agent_id=user["agent_id"],
            active=user["active"]
        )

async def get_current_admin_user(current_user: UserInDB = Depends(get_current_user)) -> UserInDB:
    """Verify current user is admin or super_admin"""
    if current_user.role not in ["admin", "super_admin"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    return current_user

async def get_current_super_admin_user(current_user: UserInDB = Depends(get_current_user)) -> UserInDB:
    """Verify current user is super_admin"""
    if current_user.role != "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin permissions required"
        )
    return current_user

# Helper Functions
def get_user_accessible_sites(cursor, user: UserInDB) -> List[str]:
    """
    Get list of sites accessible to a user based on their role.
    Returns all site names for admins, agent's assigned sites for regular users.
    """
    if user.role in ["admin", "super_admin"]:
        # Admins can access all sites
        return []  # Empty list means no filtering (all sites)

    # Regular users - get their agent's assigned sites
    agent_sites = cursor.execute(
        "SELECT site FROM agent_sites WHERE agent_id = ? ORDER BY site",
        (user.agent_id,)
    ).fetchall()

    return [s["site"] for s in agent_sites]

SUB_AGENT_NAME = "Sub"
SUB_AGENT_CINC_ID = "MM5961B5448FEA4EDCAD4878ACFF9744C4"


def ensure_sub_agent():
    """Create the "Sub" agent if missing, keep it active, and keep its CINC ID current."""
    with get_db() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT OR IGNORE INTO agents (name, cinc_id) VALUES (?, ?)",
                (SUB_AGENT_NAME, SUB_AGENT_CINC_ID)
            )
            cursor.execute(
                "UPDATE agents SET active = 1, cinc_id = ? WHERE name = ?",
                (SUB_AGENT_CINC_ID, SUB_AGENT_NAME)
            )
            conn.commit()
        except sqlite3.IntegrityError as e:
            conn.rollback()
            print(f"Could not set up Sub agent (CINC ID already used by another agent?): {e}")


def sync_to_zapier(visitor_data: dict, agent_data: dict) -> dict:
    """
    Send lead data to Zapier webhook
    The webhook will handle forwarding to CINC or other systems
    """
    if not ZAPIER_WEBHOOK_URL:
        return {"success": False, "error": "Zapier webhook URL not configured"}

    try:
        # Split name into first and last
        name_parts = visitor_data["buyer_name"].split()
        first_name = name_parts[0] if name_parts else ""
        last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

        # Prepare comprehensive payload for Zapier
        # Use placeholder phone if none provided (some CRMs require phone number)
        phone = visitor_data.get("buyer_phone", "")
        if phone:
            phone = phone.strip() if isinstance(phone, str) else str(phone)
        if not phone:
            phone = "5555555555"

        payload = {
            "type": "lead",  # Distinguish from note updates

            # Buyer Information
            "firstName": first_name,
            "lastName": last_name,
            "fullName": visitor_data["buyer_name"],
            "email": visitor_data.get("buyer_email", ""),
            "phone": phone,

            # Agent Information
            "agentName": agent_data.get("name", ""),
            "agentEmail": agent_data.get("email", ""),
            "agentCincId": agent_data.get("cinc_id", ""),
            "site": visitor_data["site"],

            # Visit Information
            "firstVisit": "Yes" if visitor_data.get("first_visit") else "No",
            "interestedIn": visitor_data.get("interested_in", []),

            # Timeline & Details
            "purchaseTimeline": visitor_data.get("purchase_timeline", ""),
            "priceRange": visitor_data.get("price_range", ""),

            # Representation
            "represented": "Yes" if visitor_data.get("represented") else "No",
            "cobrokerName": visitor_data.get("cobroker_name", ""),

            # Location
            "isLocal": "Yes" if visitor_data.get("is_local") else "No",
            "buyerState": visitor_data.get("buyer_state", ""),

            # Occupation
            "occupation": visitor_data.get("occupation", ""),
            "occupationOther": visitor_data.get("occupation_other", ""),

            # Discovery
            "discoveryMethod": visitor_data.get("discovery_method", ""),

            # Builder Preferences
            "buildersRequested": visitor_data.get("builders_requested", []),

            # Sales Status
            "offerOnTable": "Yes" if visitor_data.get("offer_on_table") else "No",
            "finalizedContracts": "Yes" if visitor_data.get("finalized_contracts") else "No",

            # Notes
            "notes": visitor_data.get("notes", ""),

            # Legacy Fields (for backward compatibility)
            "locationLooking": visitor_data.get("location_looking", ""),
            "locationCurrent": visitor_data.get("location_current", ""),
            "representingAgent": visitor_data.get("agent_name", ""),

            # Metadata
            "source": "New Homes Lead Tracker",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "visitDate": visitor_data.get("created_at", datetime.now(timezone.utc).isoformat())
        }

        # Send to Zapier webhook
        response = requests.post(
            ZAPIER_WEBHOOK_URL,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10
        )

        response.raise_for_status()

        # Zapier webhooks typically return 200 with success
        return {"success": True, "zapier_response": response.status_code}

    except requests.exceptions.RequestException as e:
        return {"success": False, "error": str(e)}

def sync_note_to_zapier(note_data: dict, visitor_data: dict, agent_data: dict) -> dict:
    """
    Send note/comment to Zapier webhook for syncing to CINC
    """
    if not ZAPIER_WEBHOOK_URL:
        return {"success": False, "error": "Zapier webhook URL not configured"}

    try:
        # Prepare payload for note sync
        payload = {
            "type": "note",  # Distinguish from lead creation
            "note": note_data["note"],
            "noteTimestamp": note_data.get("created_at", datetime.now(timezone.utc).isoformat()),

            # Visitor/Lead Information
            "leadName": visitor_data.get("buyer_name", ""),
            "leadEmail": visitor_data.get("buyer_email", ""),
            "leadPhone": visitor_data.get("buyer_phone", ""),
            "cincLeadId": visitor_data.get("cinc_lead_id", ""),  # If we have the CINC lead ID

            # Agent Information
            "agentName": agent_data.get("name", ""),
            "agentEmail": agent_data.get("email", ""),
            "agentCincId": agent_data.get("cinc_id", ""),

            # Metadata
            "site": visitor_data.get("site", ""),
            "source": "New Homes Lead Tracker - Note",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

        # Send to Zapier webhook
        response = requests.post(
            ZAPIER_WEBHOOK_URL,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10
        )

        response.raise_for_status()
        return {"success": True, "zapier_response": response.status_code}

    except requests.exceptions.RequestException as e:
        return {"success": False, "error": str(e)}

def sync_represented_followup_to_zapier(visitor: sqlite3.Row, days_elapsed: int) -> dict:
    """
    Notify the user who logged a represented visitor that 60 days have passed.
    Posted to a dedicated Zapier webhook which sends the actual email.
    """
    if not ZAPIER_REPRESENTED_FOLLOWUP_WEBHOOK_URL:
        return {"success": False, "error": "Represented follow-up webhook URL not configured"}

    try:
        payload = {
            "type": "represented_followup",

            # Recipient
            "recipientEmail": visitor["creator_email"] or "",
            "recipientUsername": visitor["created_by_username"] or "",

            # Visitor/Lead Information
            "visitorId": visitor["id"],
            "buyerName": visitor["buyer_name"],
            "cobrokerName": visitor["cobroker_name"] or "",
            "site": visitor["site"],
            "agentName": visitor["agent_name"] or "",
            "daysElapsed": days_elapsed,
            "visitDate": visitor["created_at"],

            # Metadata
            "source": "New Homes Lead Tracker",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        response = requests.post(
            ZAPIER_REPRESENTED_FOLLOWUP_WEBHOOK_URL,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10
        )

        response.raise_for_status()
        return {"success": True, "zapier_response": response.status_code}

    except requests.exceptions.RequestException as e:
        return {"success": False, "error": str(e)}

def check_represented_followups():
    """
    Find represented visitors that turn exactly 60 days old today (relative
    to their last registration renewal, if any) and haven't been notified
    yet, and send a follow-up email via Zapier to the user who logged them.
    Using an exact match (rather than "60+ days") avoids emailing every old
    represented visitor in a single burst the first time this job runs.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        rows = cursor.execute("""
            SELECT v.id, v.buyer_name, v.cobroker_name, v.site, v.created_at,
                   v.created_by_username, a.name as agent_name,
                   u.email as creator_email,
                   CAST(JULIANDAY(DATE('now', 'localtime')) - JULIANDAY(DATE(COALESCE(v.protection_renewed_at, v.created_at), 'localtime')) AS INTEGER) as days_elapsed
            FROM visitors v
            LEFT JOIN agents a ON v.capturing_agent_id = a.id
            LEFT JOIN users u ON v.created_by_user_id = u.id
            WHERE v.represented = 1
              AND v.represented_notified_at IS NULL
              AND DATE(COALESCE(v.protection_renewed_at, v.created_at), 'localtime') = DATE('now', 'localtime', '-60 days')
        """).fetchall()

        for visitor in rows:
            if not visitor["creator_email"]:
                print(f"Represented follow-up: visitor {visitor['id']} has no user email to notify, skipping (marking as notified)")
                cursor.execute(
                    "UPDATE visitors SET represented_notified_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), visitor["id"])
                )
                continue

            result = sync_represented_followup_to_zapier(visitor, visitor["days_elapsed"])

            if result["success"]:
                cursor.execute(
                    "UPDATE visitors SET represented_notified_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), visitor["id"])
                )
            else:
                print(f"Represented follow-up: failed to notify for visitor {visitor['id']}: {result.get('error')}")

# API Endpoints

@app.get("/")
def read_root():
    return {"message": "New Homes Lead Tracker API", "version": "1.0.0"}

# Authentication Endpoints
@app.post("/login", response_model=Token)
async def login(form_data: OAuth2PasswordRequestForm = Depends()):
    """Login endpoint - returns JWT token"""
    user = authenticate_user(form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user["username"]}, expires_delta=access_token_expires
    )

    return Token(
        access_token=access_token,
        token_type="bearer",
        role=user["role"],
        username=user["username"],
        agent_id=user["agent_id"]
    )

@app.get("/me")
async def read_users_me(current_user: UserInDB = Depends(get_current_user)):
    """Get current user info"""
    return current_user

@app.post("/users")
async def create_user(user: UserCreate, current_user: UserInDB = Depends(get_current_admin_user)):
    """Create new user (admin and super_admin only)"""
    # Only super_admin can create super_admin users
    if user.role == "super_admin" and current_user.role != "super_admin":
        raise HTTPException(status_code=403, detail="Only super admin can create super admin users")

    if user.role not in ["super_admin", "admin", "user"]:
        raise HTTPException(status_code=400, detail="Invalid role")

    with get_db() as conn:
        cursor = conn.cursor()

        # Check if username exists
        existing = cursor.execute("SELECT id FROM users WHERE username = ?", (user.username,)).fetchone()
        if existing:
            raise HTTPException(status_code=400, detail="Username already exists")

        # Verify agent_id exists if provided
        if user.agent_id:
            agent = cursor.execute("SELECT id FROM agents WHERE id = ?", (user.agent_id,)).fetchone()
            if not agent:
                raise HTTPException(status_code=404, detail="Agent not found")

        # Create user
        password_hash = get_password_hash(user.password)
        cursor.execute("""
            INSERT INTO users (username, password_hash, email, role, agent_id)
            VALUES (?, ?, ?, ?, ?)
        """, (user.username, password_hash, user.email, user.role, user.agent_id))

        return {"id": cursor.lastrowid, "username": user.username, "role": user.role}

@app.get("/users")
async def list_users(current_user: UserInDB = Depends(get_current_admin_user)):
    """List all users (admin and super_admin only)"""
    with get_db() as conn:
        cursor = conn.cursor()
        users = cursor.execute("""
            SELECT u.id, u.username, u.email, u.role, u.agent_id, u.active, u.created_at, u.last_login, a.name as agent_name
            FROM users u
            LEFT JOIN agents a ON u.agent_id = a.id
            ORDER BY u.created_at DESC
        """).fetchall()

        return {"users": [dict(u) for u in users]}

@app.put("/users/{user_id}")
async def update_user(user_id: int, user_update: UserUpdate, current_user: UserInDB = Depends(get_current_admin_user)):
    """Update user (admin and super_admin only)"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Check if user exists
        existing_user = cursor.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not existing_user:
            raise HTTPException(status_code=404, detail="User not found")

        # Only super_admin can modify super_admin users
        if existing_user["role"] == "super_admin" and current_user.role != "super_admin":
            raise HTTPException(status_code=403, detail="Only super admin can modify super admin users")

        # Only super_admin can change role to super_admin
        if user_update.role == "super_admin" and current_user.role != "super_admin":
            raise HTTPException(status_code=403, detail="Only super admin can assign super admin role")

        # Verify agent_id exists if provided
        if user_update.agent_id is not None:
            agent = cursor.execute("SELECT id FROM agents WHERE id = ?", (user_update.agent_id,)).fetchone()
            if not agent:
                raise HTTPException(status_code=404, detail="Agent not found")

        # Build update query dynamically
        updates = []
        params = []

        if user_update.email is not None:
            updates.append("email = ?")
            params.append(user_update.email)

        if user_update.password is not None:
            updates.append("password_hash = ?")
            params.append(get_password_hash(user_update.password))

        if user_update.role is not None:
            if user_update.role not in ["super_admin", "admin", "user"]:
                raise HTTPException(status_code=400, detail="Invalid role")
            updates.append("role = ?")
            params.append(user_update.role)

        if user_update.agent_id is not None:
            updates.append("agent_id = ?")
            params.append(user_update.agent_id)

        if user_update.active is not None:
            updates.append("active = ?")
            params.append(1 if user_update.active else 0)

        if not updates:
            raise HTTPException(status_code=400, detail="No updates provided")

        params.append(user_id)
        query = f"UPDATE users SET {', '.join(updates)} WHERE id = ?"
        cursor.execute(query, params)

        return {"message": "User updated successfully"}

@app.delete("/users/{user_id}")
async def delete_user(user_id: int, current_user: UserInDB = Depends(get_current_admin_user)):
    """Delete/deactivate user (admin and super_admin only)"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Check if user exists
        existing_user = cursor.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not existing_user:
            raise HTTPException(status_code=404, detail="User not found")

        # Cannot delete yourself
        if user_id == current_user.id:
            raise HTTPException(status_code=400, detail="Cannot delete your own account")

        # Only super_admin can delete super_admin users
        if existing_user["role"] == "super_admin" and current_user.role != "super_admin":
            raise HTTPException(status_code=403, detail="Only super admin can delete super admin users")

        # Deactivate instead of delete to preserve data integrity
        cursor.execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))

        return {"message": "User deactivated successfully"}

@app.get("/users/me")
async def get_current_user_profile(current_user: UserInDB = Depends(get_current_user)):
    """Get current user's profile information"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Get user with agent info
        user = cursor.execute("""
            SELECT u.id, u.username, u.email, u.role, u.agent_id, a.name as agent_name, u.created_at
            FROM users u
            LEFT JOIN agents a ON u.agent_id = a.id
            WHERE u.id = ?
        """, (current_user.id,)).fetchone()

        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        return dict(user)

@app.patch("/users/me")
async def update_current_user_profile(
    profile_update: ProfileUpdate,
    current_user: UserInDB = Depends(get_current_user)
):
    """Update current user's profile (email only)"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Update email if provided
        if profile_update.email is not None:
            cursor.execute(
                "UPDATE users SET email = ? WHERE id = ?",
                (profile_update.email, current_user.id)
            )

        return {"message": "Profile updated successfully"}

@app.patch("/users/me/password")
async def change_current_user_password(
    password_change: PasswordChange,
    current_user: UserInDB = Depends(get_current_user)
):
    """Change current user's password"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Get current password hash
        user = cursor.execute(
            "SELECT password_hash FROM users WHERE id = ?",
            (current_user.id,)
        ).fetchone()

        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        # Verify current password
        if not verify_password(password_change.current_password, user["password_hash"]):
            raise HTTPException(status_code=400, detail="Current password is incorrect")

        # Hash new password
        new_password_hash = get_password_hash(password_change.new_password)

        # Update password
        cursor.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (new_password_hash, current_user.id)
        )
        conn.commit()

        return {"message": "Password changed successfully"}

@app.post("/visitors")
def create_visitor(visitor: VisitorCreate, current_user: UserInDB = Depends(get_current_user)):
    """Create new visitor and sync via Zapier webhook"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Determine capturing_agent_id based on user role
        if visitor.capturing_agent_id:
            # If capturing_agent_id is provided (admin/super_admin selecting agent)
            capturing_agent_id = visitor.capturing_agent_id
        else:
            # For regular users, use their linked agent_id
            if not current_user.agent_id:
                raise HTTPException(
                    status_code=400,
                    detail="Your user account is not linked to an agent. Please contact an administrator."
                )
            capturing_agent_id = current_user.agent_id

        # Get agent information
        agent = cursor.execute(
            "SELECT id, name, cinc_id, email FROM agents WHERE id = ?",
            (capturing_agent_id,)
        ).fetchone()

        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Convert lists to comma-separated strings for storage
        interested_in_str = ",".join(visitor.interested_in) if visitor.interested_in else None
        builders_requested_str = ",".join(visitor.builders_requested) if visitor.builders_requested else None

        # Convert enum values to strings
        occupation_str = visitor.occupation.value if visitor.occupation else None
        timeline_str = visitor.purchase_timeline.value if visitor.purchase_timeline else None
        discovery_str = visitor.discovery_method.value if visitor.discovery_method else None
        price_range_str = visitor.price_range.value if visitor.price_range else None

        # Generate placeholder email if none provided (needed for CINC lead lookup/updates)
        buyer_email = visitor.buyer_email
        if not buyer_email or (isinstance(buyer_email, str) and not buyer_email.strip()):
            random_string = str(uuid.uuid4())[:8]  # Use first 8 chars of UUID
            buyer_email = f"{random_string}@noemail.com"

        # Insert visitor with all new fields
        cursor.execute("""
            INSERT INTO visitors (
                buyer_name, secondary_visitor, buyer_phone, buyer_email, first_visit,
                interested_in, purchase_timeline, represented, cobroker_name, cobroker_email,
                is_local, buyer_state, occupation, occupation_other,
                discovery_method, builders_requested, offer_on_table,
                finalized_contracts, notes, price_range, location_looking,
                location_current, agent_name, capturing_agent_id, created_by_user_id,
                created_by_username, site
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            visitor.buyer_name, visitor.secondary_visitor, visitor.buyer_phone, buyer_email,
            visitor.first_visit, interested_in_str, timeline_str,
            visitor.represented, visitor.cobroker_name, visitor.cobroker_email, visitor.is_local,
            visitor.buyer_state, occupation_str, visitor.occupation_other,
            discovery_str, builders_requested_str, visitor.offer_on_table,
            visitor.finalized_contracts, visitor.notes, price_range_str,
            visitor.location_looking, visitor.location_current,
            visitor.agent_name, capturing_agent_id, current_user.id,
            current_user.username, visitor.site
        ))

        visitor_id = cursor.lastrowid

        # If there's an initial note, add it to visitor_notes table
        if visitor.notes and visitor.notes.strip():
            cursor.execute("""
                INSERT INTO visitor_notes (visitor_id, agent_id, note)
                VALUES (?, ?, ?)
            """, (visitor_id, capturing_agent_id, visitor.notes.strip()))

        # Sync to Zapier webhook
        visitor_dict = visitor.dict()
        visitor_dict["created_at"] = datetime.now(timezone.utc).isoformat()
        visitor_dict["buyer_email"] = buyer_email  # Use generated placeholder email if applicable

        agent_dict = {
            "name": agent["name"],
            "cinc_id": agent["cinc_id"],
            "email": agent["email"]
        }

        if visitor.represented:
            return {
                "id": visitor_id,
                "synced": False,
                "sync_error": "Skipped — visitor is represented"
            }

        zapier_result = sync_to_zapier(visitor_dict, agent_dict)

        if zapier_result["success"]:
            cursor.execute("""
                UPDATE visitors
                SET cinc_synced = 1, cinc_sync_at = ?
                WHERE id = ?
            """, (datetime.now(timezone.utc).isoformat(), visitor_id))

        return {
            "id": visitor_id,
            "synced": zapier_result["success"],
            "sync_error": zapier_result.get("error")
        }

@app.get("/visitors")
def list_visitors(
    page: int = 1,
    page_size: int = 50,
    site: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: SortField = SortField.CREATED_AT,
    sort_order: SortOrder = SortOrder.DESC,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    purchase_timeline: Optional[PurchaseTimeline] = None,
    price_range: Optional[PriceRange] = None,
    cinc_synced: Optional[bool] = None,
    protection_status: Optional[ProtectionStatus] = None,
    current_user: UserInDB = Depends(get_current_user)
):
    """
    List all visitors with pagination, search, filter, and sort.
    Users see all leads from their assigned sites, admins and super_admins see all.

    Parameters:
    - page: Page number (starts at 1)
    - page_size: Items per page (max 100)
    - site: Filter by site/community
    - search: Search in buyer name, phone, or email
    - sort_by: Field to sort by (created_at, buyer_name, site, updated_at)
    - sort_order: Sort order (asc, desc)
    - date_from: Filter by creation date (ISO format)
    - date_to: Filter by creation date (ISO format)
    - purchase_timeline: Filter by purchase timeline
    - price_range: Filter by price range
    - cinc_synced: Filter by CINC sync status (true/false)
    - protection_status: Filter by 60-day represented-visitor protection window (protected, expired, none)
    """
    # Validate pagination
    if page < 1:
        raise HTTPException(status_code=400, detail="Page must be >= 1")
    if page_size < 1 or page_size > 100:
        raise HTTPException(status_code=400, detail="Page size must be between 1 and 100")

    offset = (page - 1) * page_size

    with get_db() as conn:
        cursor = conn.cursor()

        # Build WHERE clause
        where_conditions = []
        params = []

        # Role-based filtering - users see all visitors from their assigned sites
        accessible_sites = get_user_accessible_sites(cursor, current_user)
        if accessible_sites is not None and len(accessible_sites) > 0:
            # Filter by specific sites
            placeholders = ",".join(["?" for _ in accessible_sites])
            where_conditions.append(f"site IN ({placeholders})")
            params.extend(accessible_sites)
        elif accessible_sites is not None and len(accessible_sites) == 0 and current_user.role == "user":
            # User has no assigned sites, show nothing
            where_conditions.append("1 = 0")  # Always false condition

        # Site filter
        if site:
            where_conditions.append("site = ?")
            params.append(site)

        # Search filter (name, phone, email)
        if search:
            search_term = f"%{search}%"
            where_conditions.append("(buyer_name LIKE ? OR buyer_phone LIKE ? OR buyer_email LIKE ?)")
            params.extend([search_term, search_term, search_term])

        # Date range filter
        if date_from:
            where_conditions.append("DATE(created_at, 'localtime') >= DATE(?)")
            params.append(date_from)
        if date_to:
            where_conditions.append("DATE(created_at, 'localtime') <= DATE(?)")
            params.append(date_to)

        # Purchase timeline filter
        if purchase_timeline:
            where_conditions.append("purchase_timeline = ?")
            params.append(purchase_timeline.value)

        # Price range filter
        if price_range:
            where_conditions.append("price_range = ?")
            params.append(price_range.value)

        # CINC sync filter
        if cinc_synced is not None:
            where_conditions.append("cinc_synced = ?")
            params.append(1 if cinc_synced else 0)

        # Protection status filter (60-day represented-visitor window, reset by registration renewal)
        protection_baseline = "COALESCE(protection_renewed_at, created_at)"
        if protection_status == ProtectionStatus.PROTECTED:
            where_conditions.append(
                f"(represented = 1 AND JULIANDAY(DATE('now', 'localtime')) - JULIANDAY(DATE({protection_baseline}, 'localtime')) < 60)"
            )
        elif protection_status == ProtectionStatus.EXPIRED:
            where_conditions.append(
                f"(represented = 1 AND JULIANDAY(DATE('now', 'localtime')) - JULIANDAY(DATE({protection_baseline}, 'localtime')) >= 60)"
            )
        elif protection_status == ProtectionStatus.NONE:
            where_conditions.append("(represented = 0 OR represented IS NULL)")

        # Construct WHERE clause
        where_clause = " AND ".join(where_conditions) if where_conditions else "1=1"

        # Get total count
        count_query = f"SELECT COUNT(*) as total FROM visitor_details WHERE {where_clause}"
        total = cursor.execute(count_query, params).fetchone()["total"]

        # Get paginated results with sorting
        sort_column = sort_by.value
        sort_direction = sort_order.value.upper()

        query = f"""
            SELECT * FROM visitor_details
            WHERE {where_clause}
            ORDER BY {sort_column} {sort_direction}
            LIMIT ? OFFSET ?
        """
        params.extend([page_size, offset])

        visitors = cursor.execute(query, params).fetchall()

        total_pages = (total + page_size - 1) // page_size

        return {
            "visitors": [dict(v) for v in visitors],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages
        }

@app.get("/visitors/{visitor_id}")
def get_visitor(visitor_id: int, current_user: UserInDB = Depends(get_current_user)):
    """Get single visitor with all notes. Users can only see leads from their assigned sites."""
    with get_db() as conn:
        cursor = conn.cursor()

        visitor = cursor.execute(
            "SELECT * FROM visitor_details WHERE id = ?",
            (visitor_id,)
        ).fetchone()

        if not visitor:
            raise HTTPException(status_code=404, detail="Visitor not found")

        # Users can only view visitors from their assigned sites
        accessible_sites = get_user_accessible_sites(cursor, current_user)
        if accessible_sites is not None and len(accessible_sites) > 0:
            if visitor["site"] not in accessible_sites:
                raise HTTPException(status_code=403, detail="Not authorized to view this visitor")
        elif accessible_sites is not None and len(accessible_sites) == 0 and current_user.role == "user":
            raise HTTPException(status_code=403, detail="Not authorized to view this visitor")

        notes = cursor.execute("""
            SELECT n.*, a.name as agent_name
            FROM visitor_notes n
            JOIN agents a ON n.agent_id = a.id
            WHERE n.visitor_id = ?
            ORDER BY n.created_at DESC
        """, (visitor_id,)).fetchall()

        return {
            "visitor": dict(visitor),
            "notes": [dict(n) for n in notes]
        }

@app.put("/visitors/{visitor_id}")
def update_visitor(visitor_id: int, update: VisitorUpdate, current_user: UserInDB = Depends(get_current_user)):
    """Update visitor. Users can only edit visitors they created; admins can edit any."""
    with get_db() as conn:
        cursor = conn.cursor()

        visitor = cursor.execute(
            "SELECT * FROM visitors WHERE id = ?",
            (visitor_id,)
        ).fetchone()

        if not visitor:
            raise HTTPException(status_code=404, detail="Visitor not found")

        is_admin = current_user.role in ("admin", "super_admin")
        is_creator = visitor["created_by_user_id"] == current_user.id

        if not is_admin and not is_creator:
            raise HTTPException(status_code=403, detail="Not authorized to edit this visitor")

        # Build SET clause from non-None fields
        data = update.model_dump(exclude_unset=True)
        if not data:
            raise HTTPException(status_code=400, detail="No fields to update")

        # Human-readable field labels for the change summary
        field_labels = {
            "buyer_name": "Name", "secondary_visitor": "Secondary Visitor",
            "buyer_email": "Email", "buyer_phone": "Phone",
            "first_visit": "First Visit", "represented": "Represented",
            "cobroker_name": "Co-broker", "is_local": "Local",
            "buyer_state": "State", "purchase_timeline": "Timeline",
            "price_range": "Price Range", "location_looking": "Looking In",
            "occupation": "Occupation", "occupation_other": "Occupation (Other)",
            "discovery_method": "Discovery Method", "interested_in": "Interested In",
            "builders_requested": "Builders Requested", "offer_on_table": "Offer on Table",
            "finalized_contracts": "Finalized Contracts", "site": "Site",
        }

        # Convert list/enum fields BEFORE comparison so values are comparable strings
        if "interested_in" in data:
            data["interested_in"] = ",".join(data["interested_in"]) if data["interested_in"] else None
        if "builders_requested" in data:
            data["builders_requested"] = ",".join(data["builders_requested"]) if data["builders_requested"] else None
        if "occupation" in data and data["occupation"] is not None:
            data["occupation"] = data["occupation"].value
        if "purchase_timeline" in data and data["purchase_timeline"] is not None:
            data["purchase_timeline"] = data["purchase_timeline"].value
        if "discovery_method" in data and data["discovery_method"] is not None:
            data["discovery_method"] = data["discovery_method"].value
        if "price_range" in data and data["price_range"] is not None:
            data["price_range"] = data["price_range"].value

        # SQLite stores booleans as 0/1 — normalize before comparing
        bool_fields = {"first_visit", "represented", "is_local", "offer_on_table", "finalized_contracts"}

        # Build change summary by comparing old vs new values
        changes = []
        for field, new_val in data.items():
            if field == "cobroker_email":
                continue  # collected for internal use only, not shown in the visitor log/audit trail
            old_val = visitor[field] if field in visitor.keys() else None
            label = field_labels.get(field, field)
            if field in bool_fields:
                old_val = bool(old_val)
            old_str = str(old_val) if old_val not in (None, "") else "(none)"
            new_str = str(new_val) if new_val not in (None, "") else "(none)"
            if old_str != new_str:
                changes.append(f"{label}: {old_str} → {new_str}")

        data["updated_at"] = datetime.now(timezone.utc).isoformat()

        set_clause = ", ".join(f"{k} = ?" for k in data.keys())
        values = list(data.values()) + [visitor_id]

        cursor.execute(f"UPDATE visitors SET {set_clause} WHERE id = ?", values)

        # Add an audit note and sync to CINC if anything actually changed
        if changes:
            agent_id = current_user.agent_id or visitor["capturing_agent_id"]
            note_text = f"[Edited by {current_user.username}] " + "; ".join(changes)
            created_at = datetime.now(timezone.utc).isoformat()

            cursor.execute(
                "INSERT INTO visitor_notes (visitor_id, agent_id, note) VALUES (?, ?, ?)",
                (visitor_id, agent_id, note_text)
            )

            agent = cursor.execute(
                "SELECT id, name, cinc_id, email FROM agents WHERE id = ?",
                (agent_id,)
            ).fetchone()

            conn.commit()

            if not visitor["represented"]:
                sync_note_to_zapier(
                    {"note": note_text, "created_at": created_at},
                    dict(visitor),
                    dict(agent) if agent else {}
                )
        else:
            conn.commit()

        return {"message": "Visitor updated successfully"}

@app.post("/visitors/{visitor_id}/renew-registration")
def renew_registration(visitor_id: int, current_user: UserInDB = Depends(get_current_user)):
    """
    Renew a represented visitor's 60-day protection window, resetting the
    clock to now. Clears represented_notified_at so the 60-day follow-up
    email fires again relative to the new renewal date.
    """
    with get_db() as conn:
        cursor = conn.cursor()

        visitor = cursor.execute(
            "SELECT * FROM visitors WHERE id = ?",
            (visitor_id,)
        ).fetchone()

        if not visitor:
            raise HTTPException(status_code=404, detail="Visitor not found")

        is_admin = current_user.role in ("admin", "super_admin")
        is_creator = visitor["created_by_user_id"] == current_user.id

        if not is_admin and not is_creator:
            raise HTTPException(status_code=403, detail="Not authorized to renew this visitor's registration")

        if not visitor["represented"]:
            raise HTTPException(status_code=400, detail="Only represented visitors have a protection window to renew")

        renewed_at = datetime.now(timezone.utc).isoformat()

        cursor.execute(
            "UPDATE visitors SET protection_renewed_at = ?, represented_notified_at = NULL WHERE id = ?",
            (renewed_at, visitor_id)
        )

        agent_id = current_user.agent_id or visitor["capturing_agent_id"]
        note_text = f"[Renewed by {current_user.username}] Registration renewed — 60-day protection reset"
        cursor.execute(
            "INSERT INTO visitor_notes (visitor_id, agent_id, note) VALUES (?, ?, ?)",
            (visitor_id, agent_id, note_text)
        )

        conn.commit()

        return {"message": "Registration renewed successfully", "protection_renewed_at": renewed_at}

@app.get("/visitors/check/name")
def check_visitor_name(name: str, current_user: UserInDB = Depends(get_current_user)):
    """
    Check if a visitor with the given name already exists in the database.
    Returns matching visitors with their details.
    """
    if not name or len(name.strip()) < 2:
        raise HTTPException(status_code=400, detail="Name must be at least 2 characters")

    with get_db() as conn:
        cursor = conn.cursor()

        # Search for visitors with similar names (case-insensitive)
        search_pattern = f"%{name.strip()}%"

        visitors = cursor.execute("""
            SELECT id, buyer_name, buyer_phone, buyer_email, site, created_at,
                   capturing_agent_id, agent_name
            FROM visitor_details
            WHERE LOWER(buyer_name) LIKE LOWER(?)
            ORDER BY created_at DESC
            LIMIT 10
        """, (search_pattern,)).fetchall()

        return {
            "exists": len(visitors) > 0,
            "count": len(visitors),
            "matches": [dict(v) for v in visitors]
        }

@app.post("/visitors/{visitor_id}/notes")
def add_note(visitor_id: int, note: NoteCreate, current_user: UserInDB = Depends(get_current_user)):
    """Add timestamped note to visitor and sync to CINC"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Get visitor data for sync
        visitor = cursor.execute(
            "SELECT * FROM visitors WHERE id = ?",
            (visitor_id,)
        ).fetchone()
        if not visitor:
            raise HTTPException(status_code=404, detail="Visitor not found")

        # Get agent data for sync
        agent = cursor.execute(
            "SELECT id, name, cinc_id, email FROM agents WHERE id = ?",
            (note.agent_id,)
        ).fetchone()

        # Insert note
        cursor.execute("""
            INSERT INTO visitor_notes (visitor_id, agent_id, note)
            VALUES (?, ?, ?)
        """, (visitor_id, note.agent_id, note.note))

        note_id = cursor.lastrowid
        created_at = datetime.now(timezone.utc).isoformat()

        cursor.execute("UPDATE visitors SET updated_at = ? WHERE id = ?",
                      (created_at, visitor_id))

        # Sync note to Zapier/CINC — prepend agent name so CINC shows who added it
        agent_name = agent["name"] if agent else "Unknown"
        note_data = {
            "note": f"{agent_name}: {note.note}",
            "created_at": created_at
        }
        visitor_dict = dict(visitor)
        agent_dict = dict(agent) if agent else {}

        if visitor["represented"]:
            sync_result = {"success": False, "error": "Skipped — visitor is represented"}
        else:
            sync_result = sync_note_to_zapier(note_data, visitor_dict, agent_dict)

        return {
            "id": note_id,
            "created_at": created_at,
            "synced": sync_result["success"],
            "sync_error": sync_result.get("error")
        }

@app.delete("/visitors/{visitor_id}")
def delete_visitor(visitor_id: int, current_user: UserInDB = Depends(get_current_user)):
    """
    Delete visitor (admin and super_admin only)
    Users cannot delete visitors - only admins can perform this action
    """
    # Only admins and super_admins can delete visitors
    if current_user.role not in ["admin", "super_admin"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can delete visitors"
        )

    with get_db() as conn:
        cursor = conn.cursor()

        # Check if visitor exists
        visitor = cursor.execute(
            "SELECT id, buyer_name FROM visitors WHERE id = ?",
            (visitor_id,)
        ).fetchone()

        if not visitor:
            raise HTTPException(status_code=404, detail="Visitor not found")

        # Delete associated notes first (due to foreign key)
        cursor.execute("DELETE FROM visitor_notes WHERE visitor_id = ?", (visitor_id,))

        # Delete visitor
        cursor.execute("DELETE FROM visitors WHERE id = ?", (visitor_id,))

        return {
            "message": "Visitor deleted successfully",
            "visitor_id": visitor_id,
            "visitor_name": visitor["buyer_name"]
        }

@app.get("/visitors/export/csv")
def export_visitors_csv(site: Optional[str] = None, current_user: UserInDB = Depends(get_current_user)):
    """Export visitors to CSV with all notes. Users only export their own leads."""
    with get_db() as conn:
        cursor = conn.cursor()

        # Users can only export their own visitors
        if current_user.role == "user":
            if site:
                visitors = cursor.execute(
                    "SELECT * FROM visitor_details WHERE site = ? AND capturing_agent_id = ? ORDER BY created_at DESC",
                    (site, current_user.agent_id)
                ).fetchall()
            else:
                visitors = cursor.execute(
                    "SELECT * FROM visitor_details WHERE capturing_agent_id = ? ORDER BY created_at DESC",
                    (current_user.agent_id,)
                ).fetchall()
        else:  # admin
            if site:
                visitors = cursor.execute(
                    "SELECT * FROM visitor_details WHERE site = ? ORDER BY created_at DESC",
                    (site,)
                ).fetchall()
            else:
                visitors = cursor.execute(
                    "SELECT * FROM visitor_details ORDER BY created_at DESC"
                ).fetchall()

        # Create CSV in memory with notes
        output = io.StringIO()

        # Define custom fieldnames including notes column
        base_fieldnames = [desc[0] for desc in cursor.description]
        fieldnames = base_fieldnames + ['all_notes']

        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()

        for visitor in visitors:
            visitor_dict = dict(visitor)

            # Get all notes for this visitor
            notes = cursor.execute("""
                SELECT n.note, n.created_at, a.name as agent_name
                FROM visitor_notes n
                JOIN agents a ON n.agent_id = a.id
                WHERE n.visitor_id = ?
                ORDER BY n.created_at DESC
            """, (visitor['id'],)).fetchall()

            # Format notes as a single field with line breaks
            if notes:
                notes_text = " | ".join([
                    f"[{note['created_at']} - {note['agent_name']}] {note['note']}"
                    for note in notes
                ])
                visitor_dict['all_notes'] = notes_text
            else:
                visitor_dict['all_notes'] = ''

            writer.writerow(visitor_dict)

        output.seek(0)

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=leads_export.csv"}
        )

# Agent Management
@app.get("/agents")
def list_agents(site: Optional[str] = None, current_user: UserInDB = Depends(get_current_user)):
    """List all agents with their site assignments"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Get agents with site counts
        if site:
            # Get agents assigned to specific site
            agents = cursor.execute("""
                SELECT DISTINCT a.*
                FROM agents a
                JOIN agent_sites ags ON a.id = ags.agent_id
                WHERE ags.site = ? AND a.active = 1
                ORDER BY a.name
            """, (site,)).fetchall()
        else:
            agents = cursor.execute(
                "SELECT * FROM agents WHERE active = 1 ORDER BY name"
            ).fetchall()

        # Get sites for each agent
        agents_with_sites = []
        for agent in agents:
            sites = cursor.execute(
                "SELECT site FROM agent_sites WHERE agent_id = ? ORDER BY site",
                (agent["id"],)
            ).fetchall()

            agent_dict = dict(agent)
            agent_dict["sites"] = [s["site"] for s in sites]
            agents_with_sites.append(agent_dict)

        return {"agents": agents_with_sites}

@app.put("/agents/{agent_id}")
def update_agent(
    agent_id: int,
    agent_data: AgentUpdate,
    current_user: UserInDB = Depends(get_current_admin_user)
):
    """Update agent details and site assignments (admin only)"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Check if agent exists
        agent = cursor.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Build update query dynamically
        updates = []
        params = []

        if agent_data.name is not None:
            updates.append("name = ?")
            params.append(agent_data.name)
        if agent_data.cinc_id is not None:
            updates.append("cinc_id = ?")
            params.append(agent_data.cinc_id)
        if agent_data.email is not None:
            updates.append("email = ?")
            params.append(agent_data.email)
        if agent_data.phone is not None:
            updates.append("phone = ?")
            params.append(agent_data.phone)
        if agent_data.active is not None:
            updates.append("active = ?")
            params.append(1 if agent_data.active else 0)

        # Update agent details if any fields provided
        if updates:
            params.append(agent_id)
            cursor.execute(
                f"UPDATE agents SET {', '.join(updates)} WHERE id = ?",
                params
            )

        # Update site assignments if provided
        if agent_data.sites is not None:
            # Clear existing site assignments
            cursor.execute("DELETE FROM agent_sites WHERE agent_id = ?", (agent_id,))

            # Add new site assignments
            for site in agent_data.sites:
                cursor.execute(
                    "INSERT OR IGNORE INTO agent_sites (agent_id, site) VALUES (?, ?)",
                    (agent_id, site)
                )

        conn.commit()

        # Return updated agent with sites
        updated_agent = cursor.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        agent_sites = cursor.execute(
            "SELECT site FROM agent_sites WHERE agent_id = ? ORDER BY site",
            (agent_id,)
        ).fetchall()

        result = dict(updated_agent)
        result["sites"] = [s["site"] for s in agent_sites]

        return result

@app.post("/agents")
def create_agent(
    agent_data: AgentCreateNew,
    current_user: UserInDB = Depends(get_current_admin_user)
):
    """Create new agent with site assignments (admin only)"""
    with get_db() as conn:
        cursor = conn.cursor()

        try:
            # Insert agent
            cursor.execute(
                "INSERT INTO agents (name, cinc_id, email, phone) VALUES (?, ?, ?, ?)",
                (agent_data.name, agent_data.cinc_id, agent_data.email, agent_data.phone)
            )
            agent_id = cursor.lastrowid

            # Add site assignments
            if agent_data.sites:
                for site in agent_data.sites:
                    cursor.execute(
                        "INSERT OR IGNORE INTO agent_sites (agent_id, site) VALUES (?, ?)",
                        (agent_id, site)
                    )

            conn.commit()

            # Return created agent with sites
            agent = cursor.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
            agent_sites = cursor.execute(
                "SELECT site FROM agent_sites WHERE agent_id = ? ORDER BY site",
                (agent_id,)
            ).fetchall()

            result = dict(agent)
            result["sites"] = [s["site"] for s in agent_sites]

            return result

        except sqlite3.IntegrityError as e:
            raise HTTPException(status_code=400, detail=f"Agent already exists: {str(e)}")

@app.delete("/agents/{agent_id}")
def deactivate_agent(
    agent_id: int,
    current_user: UserInDB = Depends(get_current_admin_user)
):
    """Deactivate agent (admin only) - soft delete"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Check if agent exists
        agent = cursor.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Soft delete by setting active = 0
        cursor.execute("UPDATE agents SET active = 0 WHERE id = ?", (agent_id,))
        conn.commit()

        return {"message": "Agent deactivated successfully"}

@app.get("/sites")
def list_sites():
    """Get unique list of all sites/communities from agent_sites table"""
    with get_db() as conn:
        cursor = conn.cursor()
        # Get all unique sites from agent_sites table (includes all configured sites)
        sites = cursor.execute("SELECT DISTINCT site FROM agent_sites WHERE site IS NOT NULL ORDER BY site").fetchall()
        return {"sites": [s["site"] for s in sites]}

@app.get("/stats")
def get_stats(site: Optional[str] = None, current_user: UserInDB = Depends(get_current_user)):
    """Get dashboard statistics. Users see stats from their assigned sites, admins and super_admins see all."""
    with get_db() as conn:
        cursor = conn.cursor()

        # Users only see stats from their assigned sites
        if current_user.role == "user":
            # Get sites assigned to this user's agent
            agent_sites = cursor.execute(
                "SELECT site FROM agent_sites WHERE agent_id = ?",
                (current_user.agent_id,)
            ).fetchall()
            site_list = [s["site"] for s in agent_sites]

            if not site_list:
                # No assigned sites, return zeros
                total_visitors = 0
                today_visitors = 0
                cinc_synced = 0
            elif site:
                # Filter by specific site (if it's in their assigned sites)
                if site in site_list:
                    total_visitors = cursor.execute(
                        "SELECT COUNT(*) as count FROM visitors WHERE site = ?",
                        (site,)
                    ).fetchone()["count"]

                    today_visitors = cursor.execute("""
                        SELECT COUNT(*) as count FROM visitors
                        WHERE site = ? AND DATE(created_at, 'localtime') = DATE('now', 'localtime')
                    """, (site,)).fetchone()["count"]

                    cinc_synced = cursor.execute(
                        "SELECT COUNT(*) as count FROM visitors WHERE cinc_synced = 1 AND site = ?",
                        (site,)
                    ).fetchone()["count"]
                else:
                    # Requested site not in their assigned sites
                    total_visitors = 0
                    today_visitors = 0
                    cinc_synced = 0
            else:
                # All their assigned sites
                placeholders = ",".join(["?" for _ in site_list])
                total_visitors = cursor.execute(
                    f"SELECT COUNT(*) as count FROM visitors WHERE site IN ({placeholders})",
                    site_list
                ).fetchone()["count"]

                today_visitors = cursor.execute(
                    f"""SELECT COUNT(*) as count FROM visitors
                    WHERE site IN ({placeholders}) AND DATE(created_at, 'localtime') = DATE('now', 'localtime')""",
                    site_list
                ).fetchone()["count"]

                cinc_synced = cursor.execute(
                    f"SELECT COUNT(*) as count FROM visitors WHERE cinc_synced = 1 AND site IN ({placeholders})",
                    site_list
                ).fetchone()["count"]
        else:  # admin sees all
            if site:
                total_visitors = cursor.execute(
                    "SELECT COUNT(*) as count FROM visitors WHERE site = ?", (site,)
                ).fetchone()["count"]

                today_visitors = cursor.execute("""
                    SELECT COUNT(*) as count FROM visitors
                    WHERE site = ? AND DATE(created_at, 'localtime') = DATE('now', 'localtime')
                """, (site,)).fetchone()["count"]
            else:
                total_visitors = cursor.execute(
                    "SELECT COUNT(*) as count FROM visitors"
                ).fetchone()["count"]

                today_visitors = cursor.execute("""
                    SELECT COUNT(*) as count FROM visitors
                    WHERE DATE(created_at, 'localtime') = DATE('now', 'localtime')
                """).fetchone()["count"]

            if site:
                cinc_synced = cursor.execute(
                    "SELECT COUNT(*) as count FROM visitors WHERE cinc_synced = 1 AND site = ?", (site,)
                ).fetchone()["count"]
            else:
                cinc_synced = cursor.execute(
                    "SELECT COUNT(*) as count FROM visitors WHERE cinc_synced = 1"
                ).fetchone()["count"]

        # Year-to-date visitors (Eastern time via 'localtime'), same site scoping as total_visitors
        ytd_sql = "SELECT COUNT(*) as count FROM visitors WHERE strftime('%Y', created_at, 'localtime') = strftime('%Y', 'now', 'localtime')"
        ytd_params: list = []
        if current_user.role == "user":
            if not site_list or (site and site not in site_list):
                ytd_sql = None
            elif site:
                ytd_sql += " AND site = ?"
                ytd_params = [site]
            else:
                ytd_sql += f" AND site IN ({','.join('?' for _ in site_list)})"
                ytd_params = site_list
        elif site:
            ytd_sql += " AND site = ?"
            ytd_params = [site]
        ytd_visitors = cursor.execute(ytd_sql, ytd_params).fetchone()["count"] if ytd_sql else 0

        return {
            "total_visitors": total_visitors,
            "ytd_visitors": ytd_visitors,
            "today_visitors": today_visitors,
            "cinc_synced": cinc_synced
        }

@app.get("/analytics")
def get_analytics(site: Optional[str] = None, current_user: UserInDB = Depends(get_current_user)):
    """Get analytics data for charts and graphs"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Base WHERE clause for role-based filtering
        where_clause = ""
        params = []

        if current_user.role == "user":
            where_clause = "WHERE capturing_agent_id = ?"
            params.append(current_user.agent_id)
            if site:
                where_clause += " AND site = ?"
                params.append(site)
        else:  # admin
            if site:
                where_clause = "WHERE site = ?"
                params.append(site)

        # Leads by day (last 30 days)
        leads_by_day = cursor.execute(f"""
            SELECT DATE(created_at, 'localtime') as date, COUNT(*) as count
            FROM visitors
            {where_clause}
            GROUP BY DATE(created_at, 'localtime')
            ORDER BY date DESC
            LIMIT 30
        """, params).fetchall()

        # Leads by timeline
        leads_by_timeline = cursor.execute(f"""
            SELECT purchase_timeline, COUNT(*) as count
            FROM visitors
            {where_clause}
            GROUP BY purchase_timeline
        """, params).fetchall()

        # Leads by price range
        leads_by_price = cursor.execute(f"""
            SELECT price_range, COUNT(*) as count
            FROM visitors
            {where_clause}
            GROUP BY price_range
        """, params).fetchall()

        # Leads by site/community
        leads_by_site = cursor.execute(f"""
            SELECT site, COUNT(*) as count
            FROM visitors
            {where_clause}
            GROUP BY site
            ORDER BY count DESC
        """, params).fetchall()

        # Leads by agent (admins only)
        leads_by_agent = []
        if current_user.role in ["admin", "super_admin"]:
            if site:
                # Filter agents by site and count their visitors
                leads_by_agent = cursor.execute("""
                    SELECT a.name as agent_name, COUNT(v.id) as count
                    FROM agents a
                    INNER JOIN agent_sites ags ON ags.agent_id = a.id AND ags.site = ?
                    LEFT JOIN visitors v ON a.id = v.capturing_agent_id AND v.site = ?
                    GROUP BY a.id, a.name
                    ORDER BY count DESC
                """, (site, site)).fetchall()
            else:
                # All agents and their visitor counts
                leads_by_agent = cursor.execute("""
                    SELECT a.name as agent_name, COUNT(v.id) as count
                    FROM agents a
                    LEFT JOIN visitors v ON a.id = v.capturing_agent_id
                    GROUP BY a.id, a.name
                    ORDER BY count DESC
                """).fetchall()

        # CINC sync rate
        sync_stats = cursor.execute(f"""
            SELECT
                SUM(CASE WHEN cinc_synced = 1 THEN 1 ELSE 0 END) as synced,
                SUM(CASE WHEN cinc_synced = 0 THEN 1 ELSE 0 END) as not_synced
            FROM visitors
            {where_clause}
        """, params).fetchone()

        return {
            "leads_by_day": [{"date": row["date"], "count": row["count"]} for row in leads_by_day],
            "leads_by_timeline": [{"timeline": row["purchase_timeline"] or "Unknown", "count": row["count"]} for row in leads_by_timeline],
            "leads_by_price": [{"price_range": row["price_range"] or "Unknown", "count": row["count"]} for row in leads_by_price],
            "leads_by_site": [{"site": row["site"], "count": row["count"]} for row in leads_by_site],
            "leads_by_agent": [{"agent_name": row["agent_name"], "count": row["count"]} for row in leads_by_agent],
            "sync_stats": {
                "synced": sync_stats["synced"] or 0,
                "not_synced": sync_stats["not_synced"] or 0
            }
        }

def _parse_report_dates(start_date: str, end_date: str) -> tuple[str, str]:
    """Validate and normalize report date inputs (YYYY-MM-DD)."""
    if not start_date or not end_date:
        raise HTTPException(status_code=400, detail="Both start_date and end_date are required.")

    try:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD.")

    if end < start:
        raise HTTPException(status_code=400, detail="end_date must be on or after start_date.")

    return start.isoformat(), end.isoformat()


def _format_breakdown(counter: defaultdict) -> List[dict]:
    """Convert a counter mapping into a sorted list for JSON responses."""
    return [
        {"label": label, "count": count}
        for label, count in sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    ]


@app.get("/reports/visitors")
def get_visitor_report(
    start_date: str,
    end_date: str,
    site: Optional[str] = None,
    current_user: UserInDB = Depends(get_current_user)
):
    """Return printable visitor report data for a date range with per-site breakdowns."""
    start, end = _parse_report_dates(start_date, end_date)

    with get_db() as conn:
        cursor = conn.cursor()

        where_clauses = ["DATE(v.created_at) >= ?", "DATE(v.created_at) <= ?"]
        params: List = [start, end]

        if current_user.role == "user":
            if current_user.agent_id is None:
                raise HTTPException(status_code=400, detail="User account is not linked to an agent.")
            where_clauses.append("v.capturing_agent_id = ?")
            params.append(current_user.agent_id)

        # Add site filter if provided
        if site:
            where_clauses.append("v.site = ?")
            params.append(site)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        visitors_rows = cursor.execute(
            f"""
            SELECT
                v.id,
                v.buyer_name,
                v.first_visit,
                v.interested_in,
                v.purchase_timeline,
                v.price_range,
                v.discovery_method,
                v.builders_requested,
                v.offer_on_table,
                v.finalized_contracts,
                v.cobroker_name,
                v.is_local,
                v.notes,
                v.site,
                v.cinc_synced,
                v.created_at,
                v.capturing_agent_id,
                a.name AS agent_name
            FROM visitors v
            LEFT JOIN agents a ON v.capturing_agent_id = a.id
            {where_sql}
            ORDER BY COALESCE(v.site, 'Unassigned') ASC, v.created_at ASC
            """,
            params
        ).fetchall()

        overall_total = len(visitors_rows)
        overall_synced = 0
        overall_agents = set()
        overall_timeline = defaultdict(int)
        overall_price = defaultdict(int)
        overall_first_visit = defaultdict(int)
        overall_interests = defaultdict(int)
        overall_discovery = defaultdict(int)
        overall_builders = defaultdict(int)
        overall_offer = {"Yes": 0, "No": 0}
        overall_contracts = {"Yes": 0, "No": 0}
        overall_cobroker = {"Yes": 0, "No": 0}
        overall_local = {"Yes": 0, "No": 0}
        overall_site_totals = defaultdict(int)
        overall_agent_totals = defaultdict(int)
        site_map = {}

        def ensure_site_entry(site_name: str):
            if site_name not in site_map:
                site_map[site_name] = {
                    "visitors": [],
                    "synced": 0,
                    "agent_ids": set(),
                    "agent_names": set(),
                    "timeline": defaultdict(int),
                    "price": defaultdict(int),
                }

        for row in visitors_rows:
            site_name = row["site"] or "Unassigned"
            ensure_site_entry(site_name)
            entry = site_map[site_name]
            overall_site_totals[site_name] += 1

            agent_name = row["agent_name"] or "Unassigned"
            overall_agent_totals[agent_name] += 1

            first_visit_value = row["first_visit"]
            if first_visit_value is None:
                first_visit_label = "Unknown"
            else:
                first_visit_label = "First Visit" if bool(first_visit_value) else "Returning"
            overall_first_visit[first_visit_label] += 1

            discovery_label = row["discovery_method"] or "Unknown"
            overall_discovery[discovery_label] += 1

            offer_label = "Yes" if row["offer_on_table"] else "No"
            overall_offer[offer_label] += 1

            contract_label = "Yes" if row["finalized_contracts"] else "No"
            overall_contracts[contract_label] += 1

            cobroker_label = "Yes" if row["cobroker_name"] else "No"
            overall_cobroker[cobroker_label] += 1

            local_label = "Yes" if row["is_local"] else "No"
            overall_local[local_label] += 1

            interested_in_values = [
                item.strip() for item in (row["interested_in"] or "").split(",") if item.strip()
            ]
            for value in interested_in_values:
                overall_interests[value] += 1

            builder_values = [
                item.strip() for item in (row["builders_requested"] or "").split(",") if item.strip()
            ]
            for value in builder_values:
                overall_builders[value] += 1

            # Fetch timestamped notes from visitor_notes table
            visitor_notes = cursor.execute("""
                SELECT n.note, n.created_at, a.name as agent_name
                FROM visitor_notes n
                LEFT JOIN agents a ON n.agent_id = a.id
                WHERE n.visitor_id = ?
                ORDER BY n.created_at DESC
            """, (row["id"],)).fetchall()

            # Convert notes to list of dicts
            notes_list = [
                {
                    "note": note["note"],
                    "created_at": note["created_at"],
                    "agent_name": note["agent_name"] or "Unknown"
                }
                for note in visitor_notes
            ]

            visitor = {
                "id": row["id"],
                "buyer_name": row["buyer_name"],
                "first_visit": first_visit_value if first_visit_value is None else bool(first_visit_value),
                "interested_in": interested_in_values,
                "purchase_timeline": row["purchase_timeline"] or "Unknown",
                "price_range": row["price_range"] or "Unknown",
                "discovery_method": discovery_label,
                "builders_requested": builder_values,
                "offer_on_table": bool(row["offer_on_table"]),
                "finalized_contracts": bool(row["finalized_contracts"]),
                "notes": notes_list,  # Now includes timestamped notes from visitor_notes table
                "site": site_name,
                "cinc_synced": bool(row["cinc_synced"]),
                "created_at": row["created_at"],
                "capturing_agent": agent_name,
            }

            entry["visitors"].append(visitor)

            if visitor["cinc_synced"]:
                entry["synced"] += 1
                overall_synced += 1

            agent_id = row["capturing_agent_id"]
            if agent_id is not None:
                entry["agent_ids"].add(agent_id)
                overall_agents.add(agent_id)

            if row["agent_name"]:
                entry["agent_names"].add(row["agent_name"])

            timeline_key = visitor["purchase_timeline"]
            price_key = visitor["price_range"]

            entry["timeline"][timeline_key] += 1
            entry["price"][price_key] += 1

            overall_timeline[timeline_key] += 1
            overall_price[price_key] += 1

        sites_payload = []
        for site_name in sorted(site_map.keys()):
            site_data = site_map[site_name]
            total_visitors = len(site_data["visitors"])
            synced = site_data["synced"]

            sites_payload.append({
                "site": site_name,
                "total_visitors": total_visitors,
                "cinc_synced": synced,
                "not_synced": total_visitors - synced,
                "agent_count": len(site_data["agent_ids"]),
                "agent_names": sorted(site_data["agent_names"]),
                "timeline_breakdown": _format_breakdown(site_data["timeline"]),
                "price_breakdown": _format_breakdown(site_data["price"]),
                "visitors": site_data["visitors"],
            })

        response = {
            "date_range": {
                "start": start,
                "end": end,
            },
            "overall": {
                "total_visitors": overall_total,
                "cinc_synced": overall_synced,
                "not_synced": overall_total - overall_synced,
                "site_count": len(site_map),
                "agent_count": len(overall_agents),
                "timeline_breakdown": _format_breakdown(overall_timeline),
                "price_breakdown": _format_breakdown(overall_price),
            },
            "aggregates": {
                "first_visit": _format_breakdown(overall_first_visit),
                "interested_in": _format_breakdown(overall_interests),
                "timeline": _format_breakdown(overall_timeline),
                "discovery": _format_breakdown(overall_discovery),
                "builders_requested": _format_breakdown(overall_builders),
                "offer_on_table": [
                    {"label": "Yes", "count": overall_offer["Yes"]},
                    {"label": "No", "count": overall_offer["No"]},
                ],
                "finalized_contracts": [
                    {"label": "Yes", "count": overall_contracts["Yes"]},
                    {"label": "No", "count": overall_contracts["No"]},
                ],
                "cobroker": [
                    {"label": "Yes", "count": overall_cobroker["Yes"]},
                    {"label": "No", "count": overall_cobroker["No"]},
                ],
                "local": [
                    {"label": "Yes", "count": overall_local["Yes"]},
                    {"label": "No", "count": overall_local["No"]},
                ],
                "sites": _format_breakdown(overall_site_totals),
                "agents": _format_breakdown(overall_agent_totals),
            },
            "sites": sites_payload,
        }

        return response

@app.post("/admin/check-represented-followups")
def trigger_represented_followup_check(current_user: UserInDB = Depends(get_current_admin_user)):
    """Manually run the 60-day represented follow-up check (admin only, for testing)"""
    check_represented_followups()
    return {"status": "completed"}

def initialize_super_admin():
    """Initialize or update super admin user on startup"""
    try:
        with get_db() as conn:
            cursor = conn.cursor()

            # Check if super admin exists
            existing = cursor.execute(
                "SELECT id FROM users WHERE username = ?",
                (SUPER_ADMIN_USERNAME,)
            ).fetchone()

            password_hash = get_password_hash(SUPER_ADMIN_PASSWORD)

            if existing:
                # Update existing super admin
                cursor.execute("""
                    UPDATE users
                    SET password_hash = ?, email = ?, role = 'super_admin', active = 1
                    WHERE username = ?
                """, (password_hash, SUPER_ADMIN_EMAIL, SUPER_ADMIN_USERNAME))
                print(f"✅ Super admin '{SUPER_ADMIN_USERNAME}' updated")
            else:
                # Create new super admin
                cursor.execute("""
                    INSERT INTO users (username, password_hash, email, role, agent_id, active)
                    VALUES (?, ?, ?, 'super_admin', NULL, 1)
                """, (SUPER_ADMIN_USERNAME, password_hash, SUPER_ADMIN_EMAIL))
                print(f"✅ Super admin '{SUPER_ADMIN_USERNAME}' created")

    except Exception as e:
        print(f"❌ Error initializing super admin: {e}")

# Startup logic moved to lifespan context manager

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
