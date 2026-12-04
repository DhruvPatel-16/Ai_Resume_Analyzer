import os
import uuid
import base64
from urllib.parse import quote
from typing import List, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, status
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session
from datetime import datetime, timezone

from backend.app.core.config import settings
from backend.app.db.session import get_db, on_vercel
from backend.app.db.models import User, Resume, ResumeSkill, Recommendation
from backend.app.api.deps import get_current_user
from backend.app.parsers.pdf_parser import extract_text_from_pdf, PDFParseError
from backend.app.parsers.docx_parser import extract_text_from_docx, DOCXParseError
from backend.app.nlp.cleaner import clean_text
from backend.app.nlp.sections import detect_sections, get_section_status
from backend.app.nlp.skills import extract_skills_from_text
from backend.app.nlp.entities import (
    extract_personal_info,
    extract_education,
    extract_experience,
    extract_projects,
)
from backend.app.scoring.ats_scorer import calculate_ats_score
from backend.app.ai.recommendations import generate_recommendations, generate_skill_roadmap

router = APIRouter(prefix="/resumes", tags=["Resumes"])

ALLOWED_EXTENSIONS = {".pdf", ".docx"}
MAX_FILE_SIZE_MB = min(settings.MAX_FILE_SIZE_MB, 4) if on_vercel else settings.MAX_FILE_SIZE_MB
MAX_FILE_SIZE = MAX_FILE_SIZE_MB * 1024 * 1024

def process_resume_content(filename: str, file_bytes: bytes) -> Dict[str, Any]:
    """Orchestrates the entire extraction, parsing, NLP, and ATS scoring pipeline."""
    ext = os.path.splitext(filename)[1].lower()

    if ext == ".pdf":
        raw_text, meta = extract_text_from_pdf(file_bytes)
    elif ext == ".docx":
        raw_text, meta = extract_text_from_docx(file_bytes)
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file format. Please upload a PDF or DOCX document.",
        )

    # Clean text
    cleaned_text = clean_text(raw_text)

    # Detect sections
    sections = detect_sections(cleaned_text)
    section_status = get_section_status(sections)

    # Entities extraction
    header_text = sections.get("header", "")
    personal_info = extract_personal_info(cleaned_text, header_text)
    education_list = extract_education(sections.get("education", ""))
    experience_list = extract_experience(sections.get("experience", ""))
    projects_list = extract_projects(sections.get("projects", ""))

    # Extract skills
    exp_text = sections.get("experience", "")
    proj_text = sections.get("projects", "")
    skills_data = extract_skills_from_text(cleaned_text, exp_text, proj_text)

    # Separate technical vs soft skills
    tech_skills = [s for s in skills_data if s["category"] != "Soft Skills"]
    soft_skills = [s for s in skills_data if s["category"] == "Soft Skills"]

    # Calculate ATS score
    ats_result = calculate_ats_score(
        sections,
        skills_data,
        education_list,
        experience_list,
        projects_list,
        personal_info,
    )

    # Generate initial missing skills & recommendations
    # Standard missing skills benchmark
    benchmark_missing = [
        {"name": "AWS", "priority": "high", "reason": "Mentioned in 85%+ of cloud and backend specifications"},
        {"name": "Docker", "priority": "high", "reason": "Core standard containerization tool for modern infrastructure"},
        {"name": "Kubernetes", "priority": "medium", "reason": "Standard orchestrator for containerized workloads"},
        {"name": "Terraform", "priority": "medium", "reason": "Commonly expected for Infrastructure as Code"},
    ]
    # Filter out skills the user actually has
    user_skill_names = {s["name"].lower() for s in skills_data}
    missing_skills = [m for m in benchmark_missing if m["name"].lower() not in user_skill_names]

    recs = generate_recommendations(skills_data, missing_skills, ats_result)
    roadmap = generate_skill_roadmap(missing_skills)

    # Keywords analysis
    keywords = [
        {"word": s["name"], "frequency": s.get("frequency", 1), "inJD": True, "category": "skill"}
        for s in tech_skills[:8]
    ]

    analysis_payload = {
        "filename": filename,
        "uploadedAt": datetime.now(timezone.utc).strftime("%b %d, %Y"),
        "atsScore": ats_result["ats_score"],
        "jobMatchScore": min(max(round(ats_result["ats_score"] * 0.95), 50), 98),
        "sections": section_status,
        "personal": personal_info,
        "education": education_list,
        "experience": experience_list,
        "projects": projects_list,
        "technicalSkills": tech_skills,
        "softSkills": soft_skills,
        "missingSkills": missing_skills,
        "atsBreakdown": ats_result["breakdown"],
        "qualityChecks": ats_result["quality_checks"],
        "highReasons": ats_result["high_reasons"],
        "improvementReasons": ats_result["improvement_reasons"],
        "recommendations": recs,
        "skillRoadmap": roadmap,
        "keywords": keywords,
        "extractedText": cleaned_text,
    }

    return analysis_payload

@router.post("/upload")
async def upload_resume(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Accepts a PDF or DOCX resume, validates it, extracts text and entities,
    computes ATS score, stores the record in the database, and returns the full analysis.
    """
    filename = file.filename or "resume.pdf"
    ext = os.path.splitext(filename)[1].lower()

    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file format. Please upload a PDF or DOCX file.",
        )

    file_bytes = await file.read(MAX_FILE_SIZE + 1)
    if len(file_bytes) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File is too large. Maximum size is {MAX_FILE_SIZE_MB} MiB.",
        )

    try:
        analysis_data = process_resume_content(filename, file_bytes)
    except (PDFParseError, DOCXParseError) as pe:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(pe))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"An error occurred while parsing the resume: {str(e)}",
        )

    # Persist in DB
    user_id = current_user.id
    
    # Mark existing resumes inactive if same user
    if user_id:
        db.query(Resume).filter(Resume.user_id == user_id).update({"is_active": False})

    resume_id = str(uuid.uuid4())
    resume = Resume(
        id=resume_id,
        user_id=user_id,
        filename=filename,
        file_type=ext.lstrip("."),
        file_size=len(file_bytes),

        file_data=base64.b64encode(file_bytes).decode("utf-8"),
        extracted_text=analysis_data["extractedText"],
        raw_data=analysis_data,
        ats_score=float(analysis_data["atsScore"]),
        is_active=True,
    )
    db.add(resume)
    db.flush()

    # Add resume skills to DB
    for s in analysis_data["technicalSkills"]:
        db.add(ResumeSkill(
            resume_id=resume.id,
            name=s["name"],
            category=s["category"],
            confidence=s.get("confidence", 1.0),
            level=s.get("level", 75),
        ))
    db.commit()

    analysis_data["id"] = resume.id
    analysis_data["downloadUrl"] = f"/api/resumes/{resume.id}/download"
    analysis_data["previewUrl"] = f"/api/resumes/{resume.id}/preview"
    return analysis_data

@router.post("/batch-upload")
async def batch_upload_resumes(
    files: List[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Accepts multiple PDF or DOCX resumes, processes each through the extraction,
    NLP, and ATS scoring pipeline, and stores them in DB.
    """
    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No files provided for batch upload.",
        )

    user_id = current_user.id

    successful = []
    failed = []
    latest_analysis = None

    for f in files:
        filename = f.filename or "resume.pdf"
        ext = os.path.splitext(filename)[1].lower()

        if ext not in ALLOWED_EXTENSIONS:
            failed.append({
                "filename": filename,
                "error": f"Unsupported format '{ext}'. Must be .pdf or .docx.",
            })
            continue

        try:
            file_bytes = await f.read(MAX_FILE_SIZE + 1)
            if len(file_bytes) > MAX_FILE_SIZE:
                failed.append({
                    "filename": filename,
                    "error": f"File exceeds the {MAX_FILE_SIZE_MB} MiB limit.",
                })
                continue

            analysis_data = process_resume_content(filename, file_bytes)

            resume_id = str(uuid.uuid4())
            resume = Resume(
                id=resume_id,
                user_id=user_id,
                filename=filename,
                file_type=ext.lstrip("."),
                file_size=len(file_bytes),

                file_data=base64.b64encode(file_bytes).decode("utf-8"),
                extracted_text=analysis_data["extractedText"],
                raw_data=analysis_data,
                ats_score=float(analysis_data["atsScore"]),
                is_active=False,
            )
            db.add(resume)
            db.flush()

            for s in analysis_data.get("technicalSkills", []):
                db.add(ResumeSkill(
                    resume_id=resume.id,
                    name=s["name"],
                    category=s["category"],
                    confidence=s.get("confidence", 1.0),
                    level=s.get("level", 75),
                ))
            db.commit()

            analysis_data["id"] = resume.id
            analysis_data["downloadUrl"] = f"/api/resumes/{resume.id}/download"
            analysis_data["previewUrl"] = f"/api/resumes/{resume.id}/preview"

            successful.append({
                "id": resume.id,
                "filename": filename,
                "atsScore": int(analysis_data["atsScore"]),
                "jobMatchScore": int(analysis_data.get("jobMatchScore", 75)),
                "skillsCount": len(analysis_data.get("technicalSkills", [])) + len(analysis_data.get("softSkills", [])),
                "name": analysis_data.get("personal", {}).get("name", "Candidate"),
                "downloadUrl": analysis_data["downloadUrl"],
                "previewUrl": analysis_data["previewUrl"],
            })
            latest_analysis = analysis_data

        except Exception as e:
            db.rollback()
            failed.append({
                "filename": filename,
                "error": str(e) if isinstance(e, (PDFParseError, DOCXParseError)) else "Could not process this file.",
            })

    # Set the most recently uploaded valid resume as active
    if successful and latest_analysis:
        if user_id:
            db.query(Resume).filter(Resume.user_id == user_id).update({"is_active": False})
        latest_id = successful[-1]["id"]
        db.query(Resume).filter(Resume.id == latest_id).update({"is_active": True})
        db.commit()

    return {
        "total": len(files),
        "successful": len(successful),
        "failed": len(failed),
        "resumes": successful,
        "errors": failed,
        "activeAnalysis": latest_analysis,
    }

def document_response(resume: Resume, disposition: str):
    media_type = ("application/pdf" if resume.file_type == "pdf" else
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    name = quote(os.path.basename(resume.filename), safe="")
    headers = {"Content-Disposition": f"{disposition}; filename*=UTF-8''{name}",
               "Cache-Control": "private, no-store"}
    if resume.file_data:
        return Response(base64.b64decode(resume.file_data), media_type=media_type, headers=headers)
    # Older installations stored the original document only in their upload directory.
    if resume.file_path:
        path = os.path.realpath(resume.file_path)
        root = os.path.realpath(settings.UPLOAD_DIR)
        if path.startswith(root + os.sep) and os.path.isfile(path):
            return FileResponse(path, media_type=media_type, headers=headers)
    raise HTTPException(status_code=404, detail="Original resume document is unavailable.")


@router.get("")
def list_resumes(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lists resumes for current user or recent active resumes."""
    query = db.query(Resume).filter(Resume.user_id == current_user.id)
    resumes = query.order_by(Resume.created_at.desc()).all()
    
    results = []
    for r in resumes:
        results.append({
            "id": r.id,
            "filename": r.filename,
            "uploadedAt": r.created_at.strftime("%b %d, %Y"),
            "atsScore": int(r.ats_score),
            "jobMatch": min(max(int(r.ats_score * 0.95), 50), 98),
            "skills": len(r.skills) if r.skills else 15,
            "active": r.is_active,
            "downloadUrl": f"/api/resumes/{r.id}/download",
            "previewUrl": f"/api/resumes/{r.id}/preview",
        })
    return results

class CompareRequest(BaseModel):
    resume_ids: List[str]

@router.post("/compare")
def compare_resumes(
    body: CompareRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Compares 2 or more resumes, computing comparative metrics,
    shared vs unique skills, and category rankings.
    """
    if not body.resume_ids or len(body.resume_ids) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least 2 resume IDs are required for comparison.",
        )

    resumes = db.query(Resume).filter(Resume.user_id == current_user.id, Resume.id.in_(body.resume_ids)).all()
    if len(resumes) < 2 or len(resumes) != len(set(body.resume_ids)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Fewer than 2 valid resumes were found for the provided IDs.",
        )

    id_map = {r.id: r for r in resumes}
    ordered_resumes = [id_map[rid] for rid in body.resume_ids if rid in id_map]

    items = []
    all_skill_sets = []

    for r in ordered_resumes:
        raw = r.raw_data or {}
        tech_skills = [
            s["name"] for s in raw.get("technicalSkills", []) if isinstance(s, dict) and "name" in s
        ]
        soft_skills = [
            s["name"] for s in raw.get("softSkills", []) if isinstance(s, dict) and "name" in s
        ]
        combined_skills = list(dict.fromkeys(tech_skills + soft_skills))
        all_skill_sets.append(set(s.lower() for s in combined_skills))

        candidate_name = raw.get("personal", {}).get("name")
        if not candidate_name or candidate_name.lower() in ("candidate", "unknown"):
            candidate_name = r.filename.replace(".pdf", "").replace(".docx", "").replace("_", " ")

        ats_breakdown = raw.get("atsBreakdown")
        if not ats_breakdown:
            sc = int(r.ats_score)
            ats_breakdown = [
                {"category": "Skills Match", "score": min(100, sc + 3), "weight": 30},
                {"category": "Keywords", "score": max(50, sc - 4), "weight": 20},
                {"category": "Experience Relevance", "score": min(100, sc + 1), "weight": 20},
                {"category": "Education", "score": min(100, sc + 5), "weight": 10},
                {"category": "Resume Structure", "score": min(100, sc + 4), "weight": 10},
                {"category": "Achievements", "score": max(50, sc - 2), "weight": 10},
            ]

        items.append({
            "id": r.id,
            "filename": r.filename,
            "uploadedAt": r.created_at.strftime("%b %d, %Y"),
            "atsScore": int(r.ats_score),
            "jobMatch": min(max(int(r.ats_score * 0.95), 50), 98),
            "skillsCount": len(combined_skills) if combined_skills else (len(r.skills) if r.skills else 15),
            "active": r.is_active,
            "downloadUrl": f"/api/resumes/{r.id}/download",
            "previewUrl": f"/api/resumes/{r.id}/preview",
            "candidateName": candidate_name,
            "education": raw.get("education", []),
            "experience": raw.get("experience", []),
            "projects": raw.get("projects", []),
            "technicalSkills": raw.get("technicalSkills", []),
            "softSkills": raw.get("softSkills", []),
            "atsBreakdown": ats_breakdown,
            "qualityChecks": raw.get("qualityChecks", []),
            "highReasons": raw.get("highReasons", []),
            "improvementReasons": raw.get("improvementReasons", []),
            "allSkills": combined_skills,
        })

    # Compute shared skills (intersection across all resumes)
    shared_skills_lower = set.intersection(*all_skill_sets) if all_skill_sets else set()
    all_combined_skills = []
    for itm in items:
        for s in itm["allSkills"]:
            if s.lower() in shared_skills_lower and s not in all_combined_skills:
                all_combined_skills.append(s)
    shared_skills = all_combined_skills

    # Compute unique skills for each resume
    for idx, itm in enumerate(items):
        other_skills = set()
        for o_idx, o_set in enumerate(all_skill_sets):
            if o_idx != idx:
                other_skills.update(o_set)
        itm["uniqueSkills"] = [s for s in itm["allSkills"] if s.lower() not in other_skills]

    best_ats_id = max(items, key=lambda x: x["atsScore"])["id"]
    best_match_id = max(items, key=lambda x: x["jobMatch"])["id"]
    most_skills_id = max(items, key=lambda x: len(x["allSkills"]))["id"]

    return {
        "resumes": items,
        "sharedSkills": shared_skills,
        "bestAtsId": best_ats_id,
        "bestMatchId": best_match_id,
        "mostSkillsId": most_skills_id,
        "totalCompared": len(items),
    }

@router.get("/{resume_id}/analysis")
def get_resume_analysis(resume_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Retrieves full parsed analysis object for a specific resume."""
    resume = db.query(Resume).filter(Resume.id == resume_id, Resume.user_id == current_user.id).first()
    if not resume:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found.")
    
    data = resume.raw_data or {}
    data["id"] = resume.id
    data["downloadUrl"] = f"/api/resumes/{resume.id}/download"
    data["previewUrl"] = f"/api/resumes/{resume.id}/preview"
    return data

@router.get("/{resume_id}/download")
def download_resume(
    resume_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Downloads the raw resume document (.pdf or .docx)."""
    resume = db.query(Resume).filter(Resume.id == resume_id, Resume.user_id == current_user.id).first()
    if not resume:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found.")

    return document_response(resume, "attachment")

@router.get("/{resume_id}/preview")
def preview_resume(
    resume_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Previews the resume document inline in browser."""
    resume = db.query(Resume).filter(Resume.id == resume_id, Resume.user_id == current_user.id).first()
    if not resume:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found.")

    return document_response(resume, "inline")

@router.delete("/{resume_id}")
def delete_resume(
    resume_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Deletes a resume and its associated data and files."""
    query = db.query(Resume).filter(Resume.id == resume_id).filter(Resume.user_id == current_user.id)
    resume = query.first()
    if not resume:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found.")
    
    # Remove file from disk if stored in uploads directory
    if resume.file_path and os.path.exists(resume.file_path):
        if settings.UPLOAD_DIR in os.path.abspath(resume.file_path):
            try:
                os.remove(resume.file_path)
            except Exception:
                pass

    db.delete(resume)
    db.commit()
    return {"status": "deleted", "id": resume_id}

@router.post("/sample")
def seed_sample_resume(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generates a full real analysis from a built-in benchmark software engineering resume."""
    sample_resume_text = """
Marcus Vance
San Francisco, CA | +1 (415) 555-0192 | marcus.vance@email.com | linkedin.com/in/marcusvance | github.com/marcusvance

PROFESSIONAL SUMMARY
Senior Backend and Full-Stack Software Engineer with 3+ years of experience building high-throughput APIs, distributed microservices, and web platforms using Python, FastAPI, React, and PostgreSQL. Proven track record reducing deployment latency by 30% and scaling systems handling 10,000+ daily transactions.

EDUCATION
B.S. Computer Science | University of Washington | 2024 | GPA: 3.82

TECHNICAL SKILLS
Programming: Python, TypeScript, JavaScript, Go, Java, SQL, Shell
Frontend: React, Next.js, HTML5, CSS3, Tailwind CSS, Redux, D3.js
Backend: FastAPI, Node.js, Express.js, Django, RESTful API, Microservices
Database: PostgreSQL, Redis, MongoDB, SQLAlchemy
DevOps & Tools: Docker, Git, GitHub Actions, Linux, Postman, Jira

WORK EXPERIENCE
Software Engineer Intern | Stripe | Jun 2025 – Aug 2025
- Built internal developer tools reducing deployment cycle time from 40 minutes to 28 minutes, adopted by 3 engineering squads.
- Implemented high-performance caching layer using Redis for API response optimization.
- Contributed to payment reconciliation service processing 10K+ daily transactions with PostgreSQL.

Frontend Engineer Intern | Figma | Jan 2025 – May 2025
- Developed real-time collaboration features using React, TypeScript, and WebSockets used by design teams.
- Optimized canvas rendering pipeline reducing frame drops by 45%.
- Built reusable component library adopted across 3 product teams.

PROJECTS
CloudPulse: High-Throughput Telemetry Ingestion Platform
- Asynchronous telemetry ingestion engine processing 800+ active agent streams with real-time analytics.
- Built using React, FastAPI, PostgreSQL, and Docker.

PR-Sentinel: Automated Pull Request Quality & Security Bot
- Open-source static analysis and code review bot integrating AST heuristics, accumulating 1.2K GitHub stars.
- Implemented with Python, OpenAI API, and GitHub Actions.
"""
    # Create a real PDF document using PyMuPDF for the sample resume
    import fitz
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 72), sample_resume_text, fontsize=10)
    pdf_bytes = doc.write()
    doc.close()

    # Process PDF through the full real parsing and analysis pipeline
    analysis = process_resume_content("Marcus_Vance_Resume.pdf", pdf_bytes)
    
    user_id = current_user.id
    resume_id = str(uuid.uuid4())
    resume = Resume(
        id=resume_id,
        user_id=user_id,
        filename="Marcus_Vance_Resume.pdf",
        file_type="pdf",
        file_size=len(pdf_bytes),
        file_data=base64.b64encode(pdf_bytes).decode("utf-8"),
        extracted_text=sample_resume_text,
        raw_data=analysis,
        ats_score=float(analysis["atsScore"]),
        is_active=True,
    )
    db.add(resume)
    db.commit()
    db.refresh(resume)

    analysis["id"] = resume.id
    analysis["downloadUrl"] = f"/api/resumes/{resume.id}/download"
    analysis["previewUrl"] = f"/api/resumes/{resume.id}/preview"
    return analysis

