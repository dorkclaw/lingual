# Lingual — Language Learning Meet Dating

## Concept
A dating app where you match with people learning the same language. Chat in that language — the app gently corrects your grammar so you learn while you flirt.

## Tech Stack
- **Backend:** Python Flask + SQLite
- **Frontend:** Server-rendered HTML + vanilla JS (no build step)
- **Chat:** Server-Sent Events for real-time, polling fallback
- **Grammar correction:** OpenAI API (language-learning model)
- **Auth:** Flask session + bcrypt

## Core Features
1. **Profiles** — native language, learning language, proficiency, bio, photos
2. **Discovery** — swipe cards (left = pass, right = like)
3. **Matching** — mutual likes → match → chat unlocked
4. **Chat** — real-time messaging with inline grammar correction
5. **Grammar correction** — AI corrects messages, inline, playful tone

## Data Model
```
users: id, name, email, password_hash, native_lang, learning_lang, proficiency, bio, photo_url, created_at
swipes: id, swiper_id, swiped_id, direction (like/pass), created_at
matches: id, user1_id, user2_id, created_at
messages: id, match_id, sender_id, body, corrected_body, created_at
```

## API Endpoints
```
POST /api/register
POST /api/login
GET  /api/profile
PUT  /api/profile
GET  /api/discover      ← next profiles to swipe
POST /api/swipe         ← {target_id, direction}
GET  /api/matches
GET  /api/chat/<match_id>/messages
POST /api/chat/<match_id>/messages  ← {body} → returns corrected_body
GET  /api/chat/<match_id>/stream   ← SSE for new messages
DELETE /api/matches/<match_id>      ← unmatch
```

## Grammar Correction
Each chat message is corrected by the AI. The correction is stored alongside the original so both users see it. Tone is friendly, playful, never harsh — we're here to learn AND date.

Correction format: original → corrected (inline annotation)

## To Run
```bash
pip install -r requirements.txt
python app.py
```