from fastapi.testclient import TestClient
from app.main import app

def test_health():
    c=TestClient(app)
    assert c.get('/health').json()['status']=='ok'

def test_docs():
    c=TestClient(app)
    assert c.get('/docs').status_code==200
