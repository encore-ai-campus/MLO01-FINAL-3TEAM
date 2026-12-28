resource "aws_cloudfront_function" "viewer" {
  provider = aws.global
  name     = "vip-${var.environment}-viewer-host"
  runtime  = "cloudfront-js-2.0"
  comment  = "Preserve the approved public hostname for Django CSRF"
  publish  = true
  code     = <<-JS
    function handler(event) {
      var req = event.request;
      var host = req.headers.host.value.toLowerCase().split(':')[0];
      if (host !== '${var.domain}' && host !== 'www.${var.domain}') {
        return {statusCode: 403, statusDescription: 'Forbidden'};
      }
      req.headers['x-vip-viewer'] = {value:host};
      return req;
    }
  JS
}
