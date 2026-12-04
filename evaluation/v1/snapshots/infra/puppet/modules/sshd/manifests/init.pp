# The SSH daemon of every node, staging and production. A mistake here locks people out.
class sshd (
  Boolean       $permit_root_login       = false,
  Boolean       $password_authentication = false,
  Array[String] $allow_groups            = lookup('sshd::allow_groups'),
) {
  package { 'openssh-server':
    ensure => installed,
  }

  file { '/etc/ssh/sshd_config':
    ensure       => file,
    owner        => 'root',
    group        => 'root',
    mode         => '0600',
    content      => template('sshd/sshd_config.erb'),
    validate_cmd => '/usr/sbin/sshd -t -f %',
    notify       => Service['ssh'],
  }

  service { 'ssh':
    ensure => running,
    enable => true,
  }
}
