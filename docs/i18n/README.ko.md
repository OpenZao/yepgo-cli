<h1 align="center">YepGo CLI</h1>

<p align="center">
  <strong>Python 3.12+ 표준 라이브러리만으로 구현된 외부 의존성 제로 초경량 AI 코딩 에이전트</strong>
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="../../README.zh-CN.md">简体中文</a> ·
  <a href="./README.ja.md">日本語</a> ·
  <strong>한국어</strong>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB.svg" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/dependencies-0-brightgreen.svg" alt="의존성 제로">
  <img src="https://img.shields.io/badge/cold%20start-~140ms-orange.svg" alt="콜드 스타트 ~140ms">
</p>

---

**YepGo CLI**는 Python 3.12+ 표준 라이브러리만으로 동작하는 **외부 의존성 제로** 터미널 AI 코딩 에이전트입니다(**총 20개 파일, 약 4,300줄, 압축 약 63 KB**). 빠른 시작 속도, 높은 Prompt Cache 적중률, 그리고 엄격한 로컬 보안을 핵심 목표로 설계되었습니다.

## 핵심 장점

- **외부 의존성 제로**: 서드파티 패키지 없이 `python -I -S` 격리 환경에서 바로 실행됩니다.
- **~140 ms 콜드 스타트 & ~30 MB 메모리**: 툴 호출을 포함한 전체 CLI 실행이 약 140 ms 만에 시작되며, 턴당 로컬 CPU 사용량은 약 3–7 ms 수준입니다.
- **Prompt Cache 최우선 아키텍처**:
  - 세션 동안 고정되는 초경량 System Prompt와 결정적 순서의 불변 `tools[]`(총 약 4.4 KB).
  - 확장 툴 채널(`find_project_tools` + `call_project_tool`)을 통해 세션 도중 추가 툴을 탐색·호출해도 KV Cache 접두사가 깨지지 않습니다.
  - `stat` 검증 기반 파일 읽기 중복 제거(`FileReadCache`), 동일 내용 쓰기 억제, 영구 HTTP/HTTPS 커넥션 풀 + 싱글톤 `SSLContext`.
- **Fail-Closed 로컬 보안 및 샌드박스**:
  - 프로젝트 루트 샌드박스로 `..` 경로 탈출, 절대 경로, 심볼릭 링크 및 Windows 디렉터리 정션 우회를 차단합니다.
  - `.yepgo/permissions.json` 기반 세밀한 권한 제어(읽기/쓰기/이름 변경/삭제 및 멀티파일 unified diff 패치 포함).
  - 위험 Shell 명령 차단 및 고위험 명령(`git push --force`, `git reset --hard` 등) 명시적 승인 요구, SSE 스트림 중단 시 즉시 실패 처리, API 키 전 구간 마스킹.
- **멀티 프로바이더 기본 지원**: DeepSeek, OpenAI, Anthropic Claude, Gemini, Kimi, GLM, MiniMax, OpenRouter 및 모든 OpenAI 호환 엔드포인트(Ollama, vLLM 등).

## 빠른 시작

**Python 3.12+**만 있으면 바로 실행할 수 있습니다.

```bash
git clone https://github.com/OpenZao/yepgo-cli.git
cd yepgo-cli

# 대화형 터미널 시작
./yepgo connect --project .          # Linux / macOS
.\yepgo.cmd connect --project .      # Windows
```

전역 `yepgo` 명령으로 설치:

```bash
pip install git+https://github.com/OpenZao/yepgo-cli.git
```

단발성 자동화 실행(`yepgo run`):

```bash
yepgo providers

export DEEPSEEK_API_KEY="sk-..."
yepgo run --provider deepseek --model deepseek-chat --project . --trust-project \
  "실패하는 테스트의 원인을 찾아 수정하고 unittest로 검증해 주세요."

# 스크립트 / CI용 JSON 출력
yepgo run --base-url https://api.openai.com/v1 --model gpt-4.1-mini \
  --project . --mode plan --trust-project --json "프로젝트 구조를 요약해 주세요."
```

## 대화형 주요 명령어

- `@경로`: 프로젝트 내 상대 경로 자동 완성
- `Esc`: 실행 중인 턴을 안전하게 중단
- 실행 중 입력 후 `Enter`: **Steering**(완료 전 실시간 수정 지시 전달)
- `/mode`, `/plan`, `/edit`: 읽기 전용 계획 모드와 편집 모드 전환
- `/diff`, `/undo`: 변경 사항 확인 및 직전 턴 파일 수정 되돌리기
- `/compact`, `/clear`, `/resume`, `/fork`, `/tree`: 컨텍스트 압축 및 WAL SQLite 세션 복원·분기
- `/usage`, `/tools`, `/provider`, `/model`: 토큰·캐시 적중률 확인 및 모델 전환

## 실측 벤치마크 (DeepSeek Flash, A/B 비교)

| 항목 | 기존 모놀리스 구조 | YepGo CLI (`yepgo_core`) | 개선 효과 |
|---|---:|---:|---:|
| 서브프로세스 콜드 스타트 (`run` + 툴 호출, n=10 중앙값) | 1,245.5 ms | **140.7 ms** | **8.85× 빠름 (-88.7%)** |
| 턴당 로컬 CPU 사용량 (64턴 세션) | 236.1 ms | **2.7 ms** | **87× 절감 (-98.9%)** |
| 최대 메모리 (RSS) | 61.4 MB | **30.1 MB** | **-51.0%** |
| System Prompt + 툴 스키마 크기 | 9,791 B | **4,373 B** | **-55.3%** |
| 단기 세션 (4×8) 입력 토큰 / 비용 | 152,912 / $0.0080 | **103,976 / $0.0068** | **-32.0% / -15.0%** |
| 장기 세션 (64턴) 평균 지연 / 총 소요 시간 | 1.233 s / 78.9 s | **0.792 s / 50.7 s** | **-35.7% 단축** |
| 장기 세션 (64턴) 캐시 적중률 | 94.28% | **95.63%** (최대 **97.9%**) | **+1.35 pp** |

> **v0.2.0**: 데스크톱 전용 코드를 분리하고 시작 시 import를 줄였습니다. 같은 머신에서 v0.1.0과 교차 A/B 측정 결과, 툴 호출을 포함한 `yepgo run` 콜드 스타트는 약 222 ms에서 약 153 ms(-31%)로, `--help`는 약 94 ms에서 약 69 ms로 단축되었으며 동작은 동일합니다. 절대 수치는 머신 부하에 따라 달라집니다.

## 테스트 실행

```bash
python -I -S -B -X utf8 -m unittest discover -s tests -v
```

## 라이선스

MIT License — 자세한 내용은 [LICENSE](../../LICENSE)를 참고하세요. 표현에 차이가 있는 경우 영문 [README.md](../../README.md)를 기준으로 합니다.
