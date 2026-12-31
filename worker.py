import logging
import os
import time
from datetime import timedelta

import requests

from app import (
    app,
    db,
    AIJob,
    AIProject,
    AIProjectMessage,
    User,
    enforce_user_plan,
    groq_project_reply,
    groq_generate_website,
    groq_generate_bot_config,
    apply_generated_bot_config,
    groq_transcribe_audio,
    AIProjectAttachment,
    publish_generated_website,
    configure_miniapp_menu_button,
    MINI_APP_URL,
    utcnow,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("botworld.ai_worker")


def process_ai_queue(batch_size=5):
    processed = 0
    with app.app_context():
        jobs = AIJob.query.filter(
            AIJob.status == "queued",
            AIJob.next_retry_at <= utcnow(),
        ).order_by(AIJob.created_at.asc()).limit(batch_size).all()

        for job in jobs:
            job.status = "processing"
            job.attempts = int(job.attempts or 0) + 1
            db.session.commit()

            project = db.session.get(AIProject, job.project_id)
            if not project:
                job.status = "failed"
                job.last_error_code = "project_missing"
                db.session.commit()
                continue

            if job.job_type == "voice_transcription":
                attachment = db.session.get(AIProjectAttachment, job.attachment_id) if job.attachment_id else None
                if not attachment:
                    answer, generated, error_code = None, None, "attachment_missing"
                else:
                    try:
                        transcript, error_code = groq_transcribe_audio(attachment)
                    except requests.RequestException:
                        transcript, error_code = None, "temporary_failure"
                    except Exception:
                        transcript, error_code = None, "temporary_failure"
                    if transcript:
                        user_message = AIProjectMessage.query.filter_by(
                            project_id=project.id,
                            attachment_id=attachment.id,
                            role="user",
                        ).first()
                        if user_message:
                            user_message.content = "Voice note transcription: " + transcript
                        job.prompt = transcript
                        job.job_type = "conversation"
                        job.attachment_id = None
                        job.status = "queued"
                        job.next_retry_at = utcnow()
                        project.status = "queued"
                        db.session.commit()
                        processed += 1
                        continue
                    answer, generated = None, None
            else:
                try:
                    if job.job_type == "website_build":
                        generated, error_code = groq_generate_website(project, job.prompt)
                        answer = None
                    elif job.job_type == "bot_build":
                        generated, error_code = groq_generate_bot_config(project, job.prompt)
                        answer = None
                    else:
                        answer, error_code = groq_project_reply(project, job.prompt)
                        generated = None
                except requests.RequestException:
                    answer, generated, error_code = None, None, "temporary_failure"
                except Exception:
                    answer, generated, error_code = None, None, "temporary_failure"

            if error_code in ("restricted_output", "configuration_failed"):
                job.status = "failed"
                job.last_error_code = error_code
                project.status = "attention"
                placeholder = AIProjectMessage.query.filter(
                    AIProjectMessage.project_id == project.id,
                    AIProjectMessage.role == "assistant",
                    AIProjectMessage.content.like("Your request has been saved.%"),
                ).order_by(AIProjectMessage.created_at.asc()).first()
                if placeholder:
                    placeholder.content = ("This generated project did not pass BOT WORLD's safety checks. Please revise the project request."
                                            if error_code == "restricted_output"
                                            else "The bot configuration could not be applied. Please revise the project details and try again.")
                db.session.commit()
                processed += 1
                continue

            if job.job_type == "bot_build" and generated:
                try:
                    created = apply_generated_bot_config(project, job.user_id, generated)
                    answer = f"Your Telegram bot @{created.username} has been configured. Open it and send /start to test it."
                    placeholder = AIProjectMessage.query.filter(
                        AIProjectMessage.project_id == project.id,
                        AIProjectMessage.role == "assistant",
                        AIProjectMessage.content.like("Your request has been saved.%"),
                    ).order_by(AIProjectMessage.created_at.asc()).first()
                    if placeholder:
                        placeholder.content = answer
                    else:
                        db.session.add(AIProjectMessage(project_id=project.id, role="assistant", content=answer))
                    job.status = "completed"
                    job.last_error_code = None
                    db.session.commit()
                    processed += 1
                    continue
                except Exception:
                    answer, generated, error_code = None, None, "configuration_failed"

            if job.job_type == "website_build" and generated:
                base_url = job.public_base_url or os.getenv("PUBLIC_BASE_URL") or MINI_APP_URL or os.getenv("WEBHOOK_BASE_URL", "")
                if not base_url:
                    answer = None
                    error_code = "publish_url_missing"
                else:
                    url = publish_generated_website(project, job.user_id, generated, base_url)
                    menu_button_configured = configure_miniapp_menu_button(project, url)
                    answer = "Your website has been published: " + url
                    if project.project_type == "mini_app" and menu_button_configured is False:
                        answer += "\nThe Mini App is live, but Telegram's menu button was not configured. Check the bot's domain settings in BotFather and set the Web App URL manually."
                    placeholder = AIProjectMessage.query.filter(
                        AIProjectMessage.project_id == project.id,
                        AIProjectMessage.role == "assistant",
                        AIProjectMessage.content.like("Your request has been saved.%"),
                    ).order_by(AIProjectMessage.created_at.asc()).first()
                    if placeholder:
                        placeholder.content = answer
                    else:
                        db.session.add(AIProjectMessage(
                            project_id=project.id,
                            role="assistant",
                            content=answer,
                        ))
                    job.status = "completed"
                    job.last_error_code = None
                    project.updated_at = utcnow()
                    db.session.commit()
                    processed += 1
                    continue

            if answer:
                placeholder = AIProjectMessage.query.filter(
                    AIProjectMessage.project_id == project.id,
                    AIProjectMessage.role == "assistant",
                    AIProjectMessage.content.like("Your request has been saved.%"),
                ).order_by(AIProjectMessage.created_at.asc()).first()
                if placeholder:
                    placeholder.content = answer
                else:
                    db.session.add(AIProjectMessage(
                        project_id=project.id,
                        role="assistant",
                        content=answer,
                    ))
                job.status = "completed"
                job.last_error_code = None
                project.status = "planning"
                project.updated_at = utcnow()
                db.session.commit()
            else:
                job.last_error_code = error_code or "temporary_failure"
                if job.attempts >= 30:
                    job.status = "failed"
                    project.status = "attention"
                    placeholder = AIProjectMessage.query.filter(
                        AIProjectMessage.project_id == project.id,
                        AIProjectMessage.role == "assistant",
                        AIProjectMessage.content.like("Your request has been saved.%"),
                    ).order_by(AIProjectMessage.created_at.asc()).first()
                    if placeholder:
                        placeholder.content = (
                            "I couldn't resume this request after several attempts. "
                            "Your project and original messages are still saved in History."
                        )
                else:
                    delay = min(60 * (2 ** min(job.attempts, 8)), 21600)
                    job.status = "queued"
                    job.next_retry_at = utcnow() + timedelta(seconds=delay)
                db.session.commit()
            processed += 1
        db.session.remove()
    return processed


def enforce_expired_premium_limits():
    with app.app_context():
        expired_users = User.query.filter(
            User.premium_until.isnot(None),
            User.premium_until <= utcnow(),
        ).all()
        for user in expired_users:
            enforce_user_plan(user)
        cutoff = utcnow() - timedelta(days=30)
        BotProcessedUpdate.query.filter(BotProcessedUpdate.created_at < cutoff).delete(synchronize_session=False)
        db.session.commit()
        db.session.remove()


def main():
    with app.app_context():
        AIJob.query.filter_by(status="processing").update({
            "status": "queued",
            "next_retry_at": utcnow(),
        })
        db.session.commit()
        db.session.remove()
    logger.info("BOT WORLD AI queue worker started.")
    last_plan_check = 0
    while True:
        try:
            process_ai_queue()
            if time.time() - last_plan_check >= 60:
                enforce_expired_premium_limits()
                last_plan_check = time.time()
        except Exception:
            logger.exception("AI queue or account maintenance cycle failed.")
        time.sleep(10)


if __name__ == "__main__":
    main()
