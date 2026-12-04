import pytest
from fastapi.testclient import TestClient
from backend.app.main import app

client = TestClient(app)

@pytest.fixture
def user_client():
    from uuid import uuid4
    with TestClient(app) as session:
        response = session.post("/api/auth/register", json={
            "name": "Test Owner", "email": f"owner-{uuid4().hex}@example.com",
            "password": "TestPass2026!",
        })
        assert response.status_code == 201
        session.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
        yield session

def test_health_endpoint():
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"

def test_auth_registration_and_login():
    reg_payload = {
        "name": "Test Engineer",
        "email": "test_engineer_unique@example.com",
        "password": "SecurePassword123!",
    }
    # Register
    res = client.post("/api/auth/register", json=reg_payload)
    assert res.status_code in (201, 400)  # 400 if already created in previous run
    
    # Login
    login_payload = {
        "email": "test_engineer_unique@example.com",
        "password": "SecurePassword123!",
    }
    res_login = client.post("/api/auth/login", json=login_payload)
    assert res_login.status_code == 200
    token_data = res_login.json()
    assert "access_token" in token_data
    assert token_data["user"]["name"] == "Test Engineer"

def test_seed_sample_resume(user_client):
    response = user_client.post("/api/resumes/sample")
    assert response.status_code == 200
    data = response.json()
    assert data["filename"] == "Marcus_Vance_Resume.pdf"
    assert data["atsScore"] >= 75
    assert len(data["technicalSkills"]) > 5
    assert len(data["education"]) >= 1
    assert len(data["experience"]) >= 1

def test_job_match_endpoint(user_client):
    jd_payload = {
        "title": "Senior Python Developer",
        "company": "Stripe",
        "description": "Looking for Python, FastAPI, PostgreSQL, Docker, AWS backend engineer.",
    }
    response = user_client.post("/api/matches", json=jd_payload)
    assert response.status_code == 200
    data = response.json()
    assert "matchScore" in data
    assert "matchedSkills" in data
    assert "missingSkills" in data
    assert len(data["multiJobComparison"]) > 0

def test_bullet_improver_endpoint(user_client):
    payload = {
        "bullet": "built a backend system using Python and FastAPI"
    }
    response = user_client.post("/api/improve/bullet", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert "improved" in data
    assert "explanation" in data
    assert data["improved"] != ""

def test_resume_download_and_preview(user_client):
    # 1. Seed a sample resume
    res = user_client.post("/api/resumes/sample")
    assert res.status_code == 200
    resume_id = res.json()["id"]

    # 2. Test download
    dl = user_client.get(f"/api/resumes/{resume_id}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/pdf"
    assert "attachment" in dl.headers.get("content-disposition", "")
    assert len(dl.content) > 100

    # 3. Test preview
    pv = user_client.get(f"/api/resumes/{resume_id}/preview")
    assert pv.status_code == 200
    assert pv.headers["content-type"] == "application/pdf"
    assert "inline" in pv.headers.get("content-disposition", "")
    assert len(pv.content) > 100

def test_compare_multiple_resumes(user_client):
    # 1. Seed two resumes
    r1 = user_client.post("/api/resumes/sample").json()["id"]
    r2 = user_client.post("/api/resumes/sample").json()["id"]

    # 2. Test comparison with 2+ resumes
    resp = user_client.post("/api/resumes/compare", json={"resume_ids": [r1, r2]})
    assert resp.status_code == 200
    data = resp.json()
    assert data["totalCompared"] == 2
    assert len(data["resumes"]) == 2
    assert "sharedSkills" in data
    assert "bestAtsId" in data

    # 3. Test validation error with less than 2 resumes
    err_resp = user_client.post("/api/resumes/compare", json={"resume_ids": [r1]})
    assert err_resp.status_code == 400

def test_batch_upload_resumes(user_client):
    from backend.tests.test_parsers import create_sample_pdf
    b1 = create_sample_pdf("Alex Chen\nSkills: Python and PostgreSQL")
    b2 = create_sample_pdf("Priya Sharma\nSkills: Java and SQL")

    files = [
        ("files", ("Alex_Chen_Resume.pdf", b1, "application/pdf")),
        ("files", ("Priya_Sharma_Resume.pdf", b2, "application/pdf")),
    ]
    resp = user_client.post("/api/resumes/batch-upload", files=files)
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    assert data["successful"] == 2
    assert data["failed"] == 0
    assert len(data["resumes"]) == 2
    assert data["activeAnalysis"] is not None



def test_saved_documents_are_private(user_client):
    from uuid import uuid4
    from backend.tests.test_parsers import create_sample_docx
    original = create_sample_docx("Resume test candidate. Skills: Python and SQL.")
    upload = user_client.post("/api/resumes/upload", files={"file": ("resume.docx", original)})
    assert upload.status_code == 200
    resume_id = upload.json()["id"]
    assert user_client.get(f"/api/resumes/{resume_id}/download").content == original
    assert client.get("/api/resumes").status_code == 401
    with TestClient(app) as second:
        account = second.post("/api/auth/register", json={
            "name": "Other User", "email": f"other-{uuid4().hex}@example.com",
            "password": "TestPass2026!",
        })
        second.headers["Authorization"] = f"Bearer {account.json()['access_token']}"
        assert second.get("/api/resumes").json() == []
        assert second.get("/api/dashboard").json()["totalResumes"] == 0
        for suffix in ("analysis", "preview", "download"):
            assert second.get(f"/api/resumes/{resume_id}/{suffix}").status_code == 404
        assert second.delete(f"/api/resumes/{resume_id}").status_code == 404


