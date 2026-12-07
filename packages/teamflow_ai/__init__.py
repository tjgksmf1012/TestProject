"""TeamFlow AI 공유 로컬 GPU 추론 코어 및 모델 허브.

실사용 TeamFlow 백엔드(:8811)와 독립형 AI Showcase Studio(:8820)가
단일 RTX 4090 GPU(24GB VRAM) 메모리를 중복 점유하지 않고
동일한 실모델(실시간 자막·실시간 번역·배치 전사/화자분리·임베딩·LLM)을
공유할 수 있도록 설계된 패키지다.
"""

__version__ = "2.0.0"
