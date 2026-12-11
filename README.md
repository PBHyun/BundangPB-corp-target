# 법인 영업 타깃 보드

국민연금 가입 사업장(공공데이터포털) + DART 공시로 지역·업종별 법인 목록을 만들어
정렬·필터 가능한 페이지로 보여줍니다. **데이터는 비밀번호로 암호화**되어 배포되므로
저장소와 페이지가 공개여도 비밀번호 없이는 목록을 볼 수 없습니다.

## 처음 한 번 설정
1. **Settings → Secrets and variables → Actions → New repository secret**
   - `DART_API_KEY` : OpenDART 인증키
   - `PAGE_PASSWORD` : 페이지 열람 비밀번호 (지점장님과 공유)
   - `MEMO_TOKEN` : 메모 저장용 GitHub 토큰 (Fine-grained, 이 저장소만, Contents 읽기·쓰기)
   - (선택) `NPS_CSV_URL` : 국민연금 파일 자동 다운로드가 막힐 때 직접 주소
2. **Settings → Pages → Build and deployment → Source: GitHub Actions**
3. **Actions → 법인 타깃 데이터 갱신 → Run workflow**

이후 매주 월요일 새벽 자동 갱신. 수동 갱신은 3번 반복.

## 컨택 상태·메모
- 기업을 누르면 상태·다음 연락일·메모 입력. '연락 일정' 탭에서 다음 연락일 순으로 확인.
- 메모는 `data/memos.enc.json` 에 페이지 비밀번호로 암호화되어 저장. 비밀번호로 들어온 사람은 누구나 저장 가능.

## 범위 바꾸기
`scripts/config.py` 의 `REGIONS`(지역·제외 동), `INDUSTRY_TAGS`(업종 키워드)만 수정.

## 데이터 출처·한계
- 국민연금: 가입자 3인 이상 법인. 평균급여는 고지금액 역산(상한 659만원 → 고연봉 기업 과소추정)
- DART: 상장사는 구조화 API, 비상장 외감은 감사보고서 본문 자동추출(검증 필요)
- 퇴직연금 사업자·거래 금융기관은 주석에 '언급된' 곳이며 거래 확정 아님. IMA 등 상품 거래는 공시 없음
