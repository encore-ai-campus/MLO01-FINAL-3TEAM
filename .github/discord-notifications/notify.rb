# frozen_string_literal: true
require "json"
require "net/http"
require "uri"
require "yaml"

module DiscordNotice
  extend self
  class Error < StandardError; end
  CONFIG = YAML.safe_load(File.read(File.join(__dir__, "events.yaml"))).freeze
  TARGET = "develop"
  SIGNAL_WORKFLOW = ".github/workflows/discord-pr-signal.yml"
  RELEASE_WORKFLOW = ".github/workflows/develop-local.yml"
  PUBLISH_WORKFLOW = ".github/workflows/ghcr-web-pilot.yml"
  PUBLISH_STAGES = {
    "gate"=>"배포 조건 검사", "publish-amd64 / publish"=>"웹 이미지 빌드·게시",
    "publish-gateway"=>"게이트웨이 이미지 게시", "promote-web"=>"GitOps 반영"
  }.freeze
  RESULTS = {"success"=>"성공", "failure"=>"실패", "timed_out"=>"시간 초과", "cancelled"=>"취소",
             "action_required"=>"조치 필요", "startup_failure"=>"시작 실패", "stale"=>"만료",
             "neutral"=>"중립", "skipped"=>"건너뜀"}.freeze
  ERRORS = %w[failure timed_out action_required startup_failure].freeze
  COLORS = {good: 0x238636, bad: 0xDA3633, info: 0x3572A5, other: 0xB8860B}.freeze
  HOOK = %r{\Ahttps://discord\.com/api/(?:v[0-9]+/)?webhooks/[0-9]{15,22}/[A-Za-z0-9_.-]{20,200}\z}

  def text(value)
    value.to_s.gsub(%r{https?://\S+}i, "〈링크 생략〉")
         .gsub(/[[:cntrl:]\u200b-\u200f\u202a-\u202e\u2066-\u2069]/, " ")
         .gsub("@", "＠").gsub(/[\\*_~|<>\x60\[\]]/) { |s| "\\#{s}" }.strip[0, 280]
  end

  def number(value)
    raise Error, "잘못된 GitHub 식별자" unless value.to_s.match?(/\A[1-9][0-9]{0,19}\z/)
    value.to_s
  end

  def sha(value)
    raise Error, "잘못된 커밋 SHA" unless value.to_s.match?(/\A[0-9a-f]{40}\z/)
    value
  end

  def github(repo)
    raise Error, "잘못된 저장소 이름" unless repo.to_s.match?(%r{\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\z})
    "https://github.com/#{repo}"
  end

  def card(type, repo, url, data = {}, result = nil)
    spec = CONFIG.fetch("events").fetch(type)
    status = result && RESULTS.fetch(result, "기타 완료")
    color = if result == "success" || type == "merged" then :good
            elsif ERRORS.include?(result) then :bad
            elsif result then :other
            else :info end
    fields = spec.fetch("fields").each_with_object([]) do |key, list|
      value = text(data[key])
      list << {name: CONFIG.fetch("labels").fetch(key), value: value, inline: !%w[title branches branch failed_jobs].include?(key)} unless value.empty?
    end
    # Discord normally places three inline fields on one row. Keep the
    # rollout details in pairs on desktop and readable when stacked on mobile.
    color = :bad if type == "production_failure"
    color = :other if type == "production_delay"
    if %w[production production_recovered].include?(type)
      color = :good
      fields = fields.each_slice(2).flat_map { |pair| pair + [{name: "\u200b", value: "\u200b", inline: true}] }
    end
    {"allowed_mentions"=>{"parse"=>[]}, "embeds"=>[{"title"=>[spec.fetch("title"), status].compact.join(" · "),
      "url"=>url, "color"=>COLORS.fetch(color), "fields"=>fields, "footer"=>{"text"=>repo}}]}
  end

  def ci_pulls(run, repo, lookup)
    listed = Array(run["pull_requests"])
    case run["event"]
    when "push"
      return unless run["head_branch"] == TARGET && run.dig("head_repository","full_name") == repo
      listed.select { |pr| pr.dig("base","ref") == TARGET }
    when "pull_request"
      # A completed (often already merged) run can omit the linked PR entirely.
      if listed.empty?
        origin = run.dig("head_repository","full_name")
        return if origin.to_s.empty? || run["head_branch"].to_s.empty?
        listed = lookup.call(repo, sha(run["head_sha"])).select do |pr|
          pr.dig("base","repo","full_name") == repo && pr.dig("head","repo","full_name") == origin &&
            pr.dig("head","ref") == run["head_branch"]
        end
      end
      # Do not guess when the same source branch is associated with different targets.
      listed if !listed.empty? && listed.all? { |pr| pr.dig("base","ref") == TARGET }
    end
  end

  # The signal supplies no user-controlled fields to Discord. Rebuild the
  # message from GitHub's PR metadata, even when workflow_run.pull_requests
  # is empty. A push to develop alone is not evidence of a merged PR.
  def pr_notice(run, repo, lookup)
    return unless run["name"] == "Discord PR signal" && run["run_attempt"] == 1 && run["conclusion"] == "success"
    source = run.dig("head_repository", "full_name")
    branch = run["head_branch"]
    return if source.to_s.empty? || branch.to_s.empty?
    revision = sha(run["head_sha"])
    opening = run["event"] == "pull_request"
    return unless opening || (run["event"] == "push" && source == repo && branch == TARGET)
    match = lambda do |pr|
      next false unless pr.dig("base","repo","full_name") == repo && pr.dig("base","ref") == TARGET
      if opening
        pr["state"] == "open" && pr.dig("head","repo","full_name") == source &&
          pr.dig("head","ref") == branch && pr.dig("head","sha") == revision
      else
        pr["state"] == "closed" && pr["merged_at"] && pr["merge_commit_sha"] == revision
      end
    end
    matches = lookup.call(repo, revision).select(&match)
    return unless matches.size == 1
    pr = matches.first
    n = number(pr["number"])
    unless opening
      # The commit-to-PR listing omits the merger.
      pr = read_api("/repos/#{repo}/pulls/#{n}")
      return unless match.call(pr) && pr["merged"] == true && number(pr["number"]) == n
    end
    card(opening ? "opened" : "merged", repo, "#{github(repo)}/pull/#{n}", {
      "pr"=>"##{n}", "title"=>pr["title"], "author"=>pr.dig("user","login"),
      "merger"=>pr.dig("merged_by","login"), "branches"=>"#{pr.dig("head","ref")} → #{TARGET}"
    })
  end

  def event(name, e, repo, jobs = nil, pulls: method(:commit_pulls))
    base = github(repo)
    return unless e.dig("repository", "full_name") == repo
    case name
    when "workflow_run"
      run = e.fetch("workflow_run")
      return unless e["action"] == "completed" && run["status"] == "completed" && !run["conclusion"].to_s.empty?
      path = run["path"] || e.dig("workflow","path")
      return pr_notice(run, repo, pulls) if path == SIGNAL_WORKFLOW
      publishing = path == PUBLISH_WORKFLOW
      return unless path == RELEASE_WORKFLOW || publishing
      if publishing
        return unless run["event"] == "push" && ERRORS.include?(run["conclusion"])
      end
      # CI green is not a deployment receipt. Only the cluster reports success.
      return if run["conclusion"] == "success"
      linked = ci_pulls(run, repo, pulls)
      return unless linked
      id, attempt = number(run["id"]), number(run.fetch("run_attempt", 1))
      result = run["conclusion"]
      prs = linked.first(4).map { |pr| "##{number(pr["number"])}" }.join(", ")
      branch = run["event"] == "pull_request" ? "#{run["head_branch"]} → #{TARGET}" : TARGET
      data = {"workflow"=>run["name"], "branch"=>branch, "commit"=>sha(run["head_sha"])[0,12],
              "trigger"=>run["event"], "attempt"=>attempt, "pr"=>prs}
      if publishing
        # Never echo arbitrary job names, logs or workflow inputs in deployment alerts.
        failures = jobs && jobs.call(repo, id, attempt)
        stages = failures.to_s.split(", ").map { |job| PUBLISH_STAGES[job] }.compact.uniq
        data["stage"] = stages.empty? ? "GHCR 게시·GitOps 반영" : stages.join(", ")
        return card("release_failure", repo, "#{base}/actions/runs/#{id}/attempts/#{attempt}", data, result)
      end
      if ERRORS.include?(result) && jobs && CONFIG["events"]["ci"]["fields"].include?("failed_jobs")
        data["failed_jobs"] = jobs.call(repo, id, attempt)
      end
      card("ci", repo, "#{base}/actions/runs/#{id}/attempts/#{attempt}", data, result)
    when "workflow_dispatch"
      card("test", repo, "#{base}/actions")
    end
  end

  def cd(repo, revision, result)
    raise Error, "잘못된 배포 결과" unless %w[success failure].include?(result)
    card("cd", repo, "#{github(repo)}/commit/#{sha(revision)}", {"branch"=>TARGET,"commit"=>revision[0,12]},result)
  end

  def http(uri, request)
    Net::HTTP.start(uri.host, uri.port, nil, nil, nil, nil,
                    use_ssl: true, open_timeout: 4, read_timeout: 7) { |connection| connection.request(request) }
  end

  def read_api(path)
    uri = URI("https://api.github.com#{path}")
    req = Net::HTTP::Get.new(uri.request_uri, {"Authorization"=>"Bearer #{ENV.fetch("GH_TOKEN")}",
          "User-Agent"=>"TiCats-CI-notifications", "Accept"=>"application/vnd.github+json"})
    res = http(uri, req)
    raise Error, "GitHub 메타데이터 조회 실패 (HTTP #{res.code})" unless res.code == "200"
    JSON.parse(res.body)
  rescue Error
    raise
  rescue StandardError
    raise Error, "GitHub 메타데이터를 조회할 수 없습니다."
  end

  def commit_pulls(repo, revision)
    rows = []
    1.upto(5) do |page|
      batch = read_api("/repos/#{repo}/commits/#{revision}/pulls?per_page=100&page=#{page}")
      rows.concat(batch)
      return rows if batch.length < 100
    end
    raise Error, "연결된 PR이 너무 많아 대상을 확정할 수 없습니다."
  end

  def failed_jobs(repo, id, attempt)
    read_api("/repos/#{repo}/actions/runs/#{id}/attempts/#{attempt}/jobs?per_page=100")
        .fetch("jobs").select { |j| ERRORS.include?(j["conclusion"]) }
        .first(5).map { |j| j["name"] }.join(", ")
  rescue StandardError
    nil # The result and run link are still useful when the Jobs API is unavailable.
  end

  def deliver(url, payload, transport = method(:http), pause = method(:sleep))
    raise Error, "Discord 기본 웹후크 URL 형식을 확인하세요." unless HOOK.match?(url)
    uri = URI(url + "?wait=true")
    request = Net::HTTP::Post.new(uri.request_uri, {"Content-Type"=>"application/json","User-Agent"=>"TiCats-CI-notifications"})
    request.body = JSON.generate(payload)
    2.times do |attempt|
      response = transport.call(uri, request)
      return if response.code == "200" # wait=true returns the created message.
      if response.code == "429" && attempt.zero?
        seconds = Float(response["Retry-After"] || (JSON.parse(response.body)["retry_after"] rescue nil)) rescue nil
        if seconds && seconds.between?(0, 5)
          pause.call(seconds)
          next
        end
      end
      raise Error, "Discord 전송 실패 (HTTP #{response.code})"
    end
  rescue Error
    raise
  rescue StandardError
    raise Error, "Discord 연결 실패"
  end
end

if $PROGRAM_NAME == __FILE__
  begin
    if ARGV.first == "cd"
      repo, revision, result = ARGV.drop(1)
      payload = DiscordNotice.cd(repo, revision, result)
      secret = STDIN.read.strip
    else
      name = ENV.fetch("GITHUB_EVENT_NAME")
      payload = DiscordNotice.event(name, JSON.parse(File.read(ENV.fetch("GITHUB_EVENT_PATH"))),
                                    ENV.fetch("GITHUB_REPOSITORY"), DiscordNotice.method(:failed_jobs))
      exit 0 unless payload
      secret = ENV["DISCORD_CICD_WEBHOOK_URL"].to_s.strip
      if secret.empty? && name != "workflow_dispatch"
        puts "::notice::DISCORD_CICD_WEBHOOK_URL 미설정. 알림을 건너뜁니다."
        exit 0
      end
    end
    DiscordNotice.deliver(secret, payload)
  rescue DiscordNotice::Error => error
    warn error.message
    exit 1
  rescue StandardError
    warn "알림 입력 또는 설정을 확인해 주세요."
    exit 1
  end
end
