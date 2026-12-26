Pod::Spec.new do |s|
  s.name = 'BobSpeech'
  s.version = '1.0.0'
  s.summary = 'Local dictation for Bob’s Special Blend'
  s.description = 'Speech recognition restricted to the device.'
  s.license = { :type => 'MIT' }
  s.author = 'Yoru Himemiya'
  s.homepage = 'https://github.com/Himemiyayoru/cocktail-agent'
  s.source = { :git => 'https://github.com/Himemiyayoru/cocktail-agent.git' }
  s.platforms = { :ios => '15.1' }
  s.swift_version = '5.9'
  s.static_framework = true
  s.dependency 'ExpoModulesCore'
  s.frameworks = 'AVFoundation', 'Speech'
  s.source_files = '**/*.swift'
  s.pod_target_xcconfig = { 'DEFINES_MODULE' => 'YES' }
end
