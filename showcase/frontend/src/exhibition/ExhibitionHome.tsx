export type ExhibitionCourseId = 'meeting' | 'voice' | 'assistant' | 'gpu';

interface ExhibitionHomeProps {
  onSelectCourse: (id: ExhibitionCourseId) => void;
  onOpenExpert: () => void;
}

const COURSES: ReadonlyArray<{
  id: ExhibitionCourseId;
  num: string;
  tag: string;
  featured?: boolean;
  duration: string;
  title: string;
  desc: string;
  highlights: string[];
  cta: string;
}> = [
  {
    id: 'meeting',
    num: '01',
    tag: '추천 · 핵심 체험',
    featured: true,
    duration: '약 10초',
    title: '회의 녹음을 10초 만에 할 일로 정리하기',
    desc: '준비된 2~3인 회의 녹음을 들려주거나, 내가 쓴 대본으로 가짜 회의 녹음을 바로 만들어 결정사항·할 일 카드·놓친 질문까지 뽑아봅니다.',
    highlights: ['2~3인 음성 자동 구분', '내 대본 녹음 즉석 생성', '할 일 + 원래 발언 연결', '삼천포·반복 탐지'],
    cta: '회의 정리 체험하기',
  },
  {
    id: 'voice',
    num: '02',
    tag: '글로벌 팀 회의 보조',
    duration: '즉시 체험',
    title: '외국인 팀원과 함께 보는 실시간 자막 · 번역',
    desc: '다국어 팀 프로젝트 회의 중 한국어·영어로 말하면 상대 언어로 즉시 자막을 띄우고, 프로젝트 고유 용어(팀명·기술 용어)가 깨지지 않게 번역합니다.',
    highlights: ['실시간 회의 자막', '한·영·일·중·스페인어 보조', '프로젝트 용어집 보존 비교'],
    cta: '다국어 회의 보조 체험하기',
  },
  {
    id: 'assistant',
    num: '03',
    tag: '거짓말 방지 · 팀 비서',
    duration: '약 2초',
    title: '지난 회의 AI에게 물어보기 (거짓말 테스트)',
    desc: '회의록을 직접 찾지 않고 질문하면 원문 근거와 함께 답합니다. 회의에 없는 엉뚱한 질문에는 솔직히 모른다고 답하는지 시험해 보세요.',
    highlights: ['원문 근거 인용 답변', '없는 내용 거절 테스트', '채팅→할 일 중복 경고'],
    cta: 'AI 비서 시험해 보기',
  },
  {
    id: 'gpu',
    num: '04',
    tag: '100% 이 PC 안에서 실행',
    duration: '눈으로 확인',
    title: '진짜 이 PC 그래픽카드로 돌아갈까?',
    desc: '외부 유료 서버를 부르지 않고, 지금 눈앞 컴퓨터의 그래픽카드 안에서 AI가 직접 계산하는 실시간 상태를 확인하세요.',
    highlights: ['외부 서버 요금 0원', '음성 외부 전송 0건', '실시간 그래픽카드 확인'],
    cta: '그래픽카드 내부 보기',
  },
];

export function ExhibitionHome({ onSelectCourse, onOpenExpert }: ExhibitionHomeProps) {
  return (
    <div className="ex-home">
      <div className="ex-home__head">
        <p className="ex-eyebrow">설명 없이 버튼만 눌러 체험하는 4가지 코스</p>
        <h1 className="ex-home__title">무엇을 먼저 체험해 볼까요?</h1>
        <p className="ex-home__sub">
          처음이시라면 <strong>01번 회의 정리 체험</strong>을 추천합니다. 키보드로 입력하지 않아도 클릭 한 번으로 바로 결과를 볼 수 있습니다.
        </p>
      </div>

      <div className="ex-mission-grid">
        {COURSES.map((course) => (
          <button
            key={course.id}
            type="button"
            className={`ex-mission-card${course.featured ? ' ex-mission-card--featured' : ''}`}
            onClick={() => onSelectCourse(course.id)}
          >
            <div className="ex-mission-card__top">
              <div className="row">
                <span className="ex-mission-num">{course.num}</span>
                <span className={`badge ${course.featured ? 'badge--accent' : ''}`}>
                  {course.tag}
                </span>
              </div>
              <span className="muted" style={{ fontSize: 12 }}>
                {course.duration}
              </span>
            </div>

            <h2 className="ex-mission-card__title">{course.title}</h2>
            <p className="ex-mission-card__desc">{course.desc}</p>

            <div className="ex-mission-card__tags">
              {course.highlights.map((h) => (
                <span key={h} className="ex-mini-tag">
                  {h}
                </span>
              ))}
            </div>

            <div className="ex-mission-card__foot">
              <span className="ex-mission-cta">
                {course.cta} <span aria-hidden="true">→</span>
              </span>
            </div>
          </button>
        ))}
      </div>

      <div className="ex-home__footer-card">
        <div>
          <strong>교수님 · 심사위원 · 개발자이신가요?</strong>
          <p className="muted" style={{ margin: '4px 0 0', fontSize: 13 }}>
            9개 AI 개별 모듈(AI-01~AI-09)에서 모델 직접 교체, 내 음성 파일 업로드, 자막·문서 파일 다운로드(SRT/Markdown/JSON)를 자세히 테스트할 수 있습니다.
          </p>
        </div>
        <button type="button" className="btn" onClick={onOpenExpert}>
          9개 상세 실험실 열기 →
        </button>
      </div>
    </div>
  );
}
