import { useCallback, useEffect, useRef, useState } from "react";
import {
  mergeFavoriteWrites,
  useFavoriteButton,
  ViralCard,
  viralIdentity,
} from "./ContentPages";
import { useStudio } from "./context";
import { loadViralVideos } from "./live";
import type { StudioVideo, StudioViralTiming } from "./types";
import { Button, Panel } from "./ui";
import { isPublishedViralVideo } from "./viralVisibility";

type HomepageResult = Awaited<ReturnType<typeof loadViralVideos>>;

function clockOffset(
  platformKey: StudioVideo["platformKey"],
  timing?: StudioViralTiming[],
) {
  const response = timing?.find((item) => item.platformKey === platformKey);
  const serverTime = response?.serverTime
    ? Date.parse(response.serverTime)
    : NaN;
  return response &&
    Number.isFinite(response.receivedAt) &&
    Number.isFinite(serverTime)
    ? response.receivedAt - serverTime
    : 0;
}

// 工作台左列按 3 列铺排，两整行共 6 张；更多精选通过「查看全部爆款」进列表页。
const HOMEPAGE_CARD_LIMIT = 6;

function selectHomepageVideos(videos: StudioVideo[]) {
  // 各平台的置顶序号独立分配；队首按推送时间合并，避免新平台上传被旧负序号挤走。
  const groups = new Map<string, StudioVideo[]>();
  const ranked = [...videos].sort(
    (left, right) =>
      (left.homepageRank ?? 2147483647) - (right.homepageRank ?? 2147483647) ||
      Date.parse(right.pushedAt ?? "") - Date.parse(left.pushedAt ?? ""),
  );
  for (const video of ranked) {
    const platform = video.platformKey ?? video.platform;
    const queue = groups.get(platform) ?? [];
    queue.push(video);
    groups.set(platform, queue);
  }
  const pushedTime = (video?: StudioVideo) =>
    Date.parse(video?.pushedAt ?? "") || 0;
  const selected: StudioVideo[] = [];
  while (selected.length < HOMEPAGE_CARD_LIMIT) {
    const queues = [...groups.values()]
      .filter((queue) => queue.length > 0)
      .sort((left, right) => pushedTime(right[0]) - pushedTime(left[0]));
    const next = queues[0]?.shift();
    if (!next) break;
    selected.push(next);
  }
  return selected;
}

export function ViralRecommendations() {
  const { review, user } = useStudio();
  // 爆款精选是公开内容池（服务端 /videos 支持匿名读取），未登录访客同样可见；
  // 未登录的点击/收藏都会被 context 的 requireLogin 引导去登录。
  return <HomepageRecommendations key={`${review}:${user.id}`} />;
}

function HomepageRecommendations() {
  const {
    data,
    navigate,
    review,
    readHomepage = loadViralVideos,
  } = useStudio();
  const favoriteButton = useFavoriteButton();
  const [homepage, setHomepage] = useState<HomepageResult>();
  const [loading, setLoading] = useState(!review);
  const [now, setNow] = useState(Date.now);
  const favoriteWrites = useRef(new Set<string>());
  const version = useRef(0);
  // 真实模式每次进入都先读当前精选，不用启动缓存闪回已下架内容。
  const source = review ? data.homepageVideos : homepage?.videos;
  const timing = review ? undefined : homepage?.timing;

  const refresh = useCallback(() => {
    setNow(Date.now());
    if (review) return;
    const request = ++version.current;
    setLoading(true);
    void readHomepage()
      .then((result) => {
        if (request !== version.current) return;
        const changed = new Set(favoriteWrites.current);
        setHomepage((current) => ({
          ...result,
          videos: mergeFavoriteWrites(
            result.videos,
            current?.videos ?? [],
            changed,
          ),
        }));
        setNow(Date.now());
      })
      .catch(() => {
        // 查询失败保留最近一次确认的集合，不退回共享缓存复活已隐藏内容。
      })
      .finally(() => {
        if (request === version.current) setLoading(false);
      });
  }, [review, readHomepage]);

  useEffect(() => {
    refresh();
    const onVisibility = () => {
      if (document.visibilityState === "visible") refresh();
    };
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      version.current++;
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [refresh]);

  // 预览用本地时间推进，真实模式只根据新回执重排，避免失败时反复补查同一个边界。
  const reviewTime = review ? now : 0;
  useEffect(() => {
    const clientNow = Math.max(Date.now(), reviewTime);
    const boundaries = (source ?? [])
      .flatMap((video) =>
        [video.homepageStartsAt, video.homepageEndsAt].map(
          (value) =>
            Date.parse(value ?? "") + clockOffset(video.platformKey, timing),
        ),
      )
      .filter((value) => Number.isFinite(value) && value > clientNow);
    for (const item of timing ?? []) {
      const boundary =
        Date.parse(item.nextChangeAt ?? "") +
        clockOffset(item.platformKey, timing);
      // 较早返回的平台可能已跨过边界：此时立即补查，不能因聚合耗时丢掉排期。
      if (Number.isFinite(boundary)) boundaries.push(boundary);
    }
    if (!boundaries.length) return;
    const timer = window.setTimeout(
      refresh,
      Math.max(
        0,
        Math.min(Math.min(...boundaries) - Date.now(), 2_147_000_000),
      ),
    );
    return () => window.clearTimeout(timer);
  }, [source, timing, refresh, reviewTime]);

  const videos = selectHomepageVideos(
    (source ?? []).filter(
      (video) =>
        video.homepageFeatured &&
        isPublishedViralVideo(
          video,
          now - clockOffset(video.platformKey, timing),
        ),
    ),
  );

  return (
    <Panel className="studio-home-recommendations">
      <div className="studio-home-section-heading">
        <h2>爆款视频精选</h2>
        <Button variant="quiet" onClick={() => navigate("viral")}>
          查看全部爆款
        </Button>
      </div>
      {videos.length ? (
        <div className="studio-home-viral-grid">
          {videos.map((video) => (
            <ViralCard
              key={video.id}
              video={video}
              active={false}
              onActivate={() => {}}
              detailReturnTo="workbench"
              favorite={favoriteButton({
                compact: true,
                video,
                savedFromServer: review ? undefined : video.isFavorite,
                onSavedChange: (saved) => {
                  if (review) return;
                  const key = viralIdentity(video);
                  favoriteWrites.current.add(key);
                  setHomepage(
                    (current) =>
                      current && {
                        ...current,
                        videos: current.videos.map((item) =>
                          viralIdentity(item) === key
                            ? { ...item, isFavorite: saved }
                            : item,
                        ),
                      },
                  );
                },
              })}
            />
          ))}
        </div>
      ) : (
        <div className="studio-home-empty-card" role="status">
          <strong>
            {loading || (review && data.loading)
              ? "正在读取推荐视频"
              : "暂无推荐视频"}
          </strong>
          {!loading && !(review && data.loading) ? (
            <Button variant="outline" onClick={() => navigate("viral")}>
              去爆款库逛逛
            </Button>
          ) : null}
        </div>
      )}
    </Panel>
  );
}
