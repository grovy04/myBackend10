# 원본 (검토용)
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class LoginRequest(BaseModel):
    userid: str
    password: str

MOCK_USER = {"userid": "user", "password": "1234"}

@app.post("/login")
def login(request: LoginRequest):
    if request.userid != MOCK_USER["userid"]:
        raise HTTPException(status_code=401, detail="사용자 아이디가 틀렸습니다")
    if request.password != MOCK_USER["password"]:
        raise HTTPException(status_code=401, detail="비밀번호가 틀렸습니다")
    return {"message": "로그인 성공"}
    
@app.get("/health")
def health() -> dict:
    return {"status": "ok"}    