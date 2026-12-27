output "region" {
  value = var.region
}

output "instance_id" {
  value = aws_instance.server.id
}

output "bucket" {
  value = aws_s3_bucket.data.bucket
}

output "shell" {
  description = "Open a shell on the server (needs the AWS CLI and its Session Manager plugin)."
  value       = "aws ssm start-session --region ${var.region} --target ${aws_instance.server.id}"
}

output "port_forwards" {
  description = "Run one per terminal, then open http://localhost:<port>."
  value = {
    for name, port in { dashboard = 8502, api = 8020, airflow = 8082 } :
    name => "aws ssm start-session --region ${var.region} --target ${aws_instance.server.id} --document-name AWS-StartPortForwardingSession --parameters portNumber=${port},localPortNumber=${port}"
  }
}
