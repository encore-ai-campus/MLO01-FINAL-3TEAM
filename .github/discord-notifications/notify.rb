# frozen_string_literal: true
require "json"
require "net/http"
require "uri"
require "yaml"

module DiscordNotice
  extend self
  class Error < StandardError; end
  CONFIG = YAML.safe_load(File.read(File.join(__dir__, "events.yaml"))).freeze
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
      list << {name: CONFIG.fetch("labels").fetch(key), value: value, inline: false} unless value.empty?
    end
    {"allowed_mentions"=>{"parse"=>[]}, "embeds"=>[{"title"=>[spec.fetch("title"), status].compact.join(" · "),
      "url"=>url, "color"=>COLORS.fetch(color), "fields"=>fields, "footer"=>{"text"=>repo}}]}
  end

  def event(name, e, repo, jobs = nil)
    base = github(repo)
    return unless e.dig("repository", "full_name") == repo
    case name
    when "pull_request_target"
      pr = e.fetch("pull_request")
      kind = if e["action"] == "opened" then "opened"
             elsif e["action"] == "closed" && pr["merged"] == true then "merged" end
      return unless kind
      n = number(pr["number"])
      card(kind, repo, "#{base}/pull/#{n}", {"pr"=>"##{n}", "title"=>pr["title"], "author"=>pr.dig("user","login"),
        "merger"=>pr.dig("merged_by","login"), "branches"=>"#{pr.dig("head","ref")} → #{pr.dig("base","ref")}"})
    when "workflow_run"
      run = e.fetch("workflow_run")
      return unless e["action"] == "completed" && run["status"] == "completed" && !run["conclusion"].to_s.empty?
      id, attempt = number(run["id"]), number(run.fetch("run_attempt", 1))
      result = run["conclusion"]
      prs = Array(run["pull_requests"]).first(4).map { |pr| "##{number(pr["number"])}" }.join(", ")
      data = {"workflow"=>run["name"], "branch"=>run["head_branch"], "commit"=>sha(run["head_sha"])[0,12],
              "trigger"=>run["event"], "attempt"=>attempt, "pr"=>prs}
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
    card("cd", repo, "#{github(repo)}/commit/#{sha(revision)}", {"branch"=>"develop","commit"=>revision[0,12]},result)
  end

  def http(uri, request)
    Net::HTTP.start(uri.host, uri.port, nil, nil, nil, nil,
                    use_ssl: true, open_timeout: 4, read_timeout: 7) { |connection| connection.request(request) }
  end

  def failed_jobs(repo, id, attempt)
    return if ENV["GH_TOKEN"].to_s.empty?
    uri = URI("https://api.github.com/repos/#{repo}/actions/runs/#{id}/attempts/#{attempt}/jobs?per_page=100")
    req = Net::HTTP::Get.new(uri.request_uri, {"Authorization"=>"Bearer #{ENV.fetch("GH_TOKEN")}",
          "User-Agent"=>"TiCats-CI-notifications", "Accept"=>"application/vnd.github+json"})
    res = http(uri, req)
    return unless res.code == "200"
    JSON.parse(res.body).fetch("jobs").select { |j| ERRORS.include?(j["conclusion"]) }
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
