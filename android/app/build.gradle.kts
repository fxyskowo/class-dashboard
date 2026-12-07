plugins {
    id("com.android.application")
}

android {
    namespace = "com.classdash"
    compileSdk = 37

    defaultConfig {
        applicationId = "com.classdash"
        minSdk = 26
        targetSdk = 26
        versionCode = 1
        versionName = "1.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
}
